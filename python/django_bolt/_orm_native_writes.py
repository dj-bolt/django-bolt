"""Compile PostgreSQL writes after Django authorizes the operation.

A miss leaves the operation with Django before the first statement is sent.
The Rust compiler resolves every identifier through a validated model schema.
"""

from __future__ import annotations

import django
from django.db import models
from django.db.backends.postgresql import compiler as pg
from django.db.models import expressions, fields, sql
from django.db.models import query as django_query
from django.db.models.constants import OnConflict
from django.db.models.expressions import Col, CombinedExpression, OrderBy
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.fields.tuple_lookups import TupleIn
from django.db.models.functions import Cast
from django.db.models.lookups import In
from django.db.models.options import Options
from django.db.models.sql import DeleteQuery, InsertQuery, Query
from django.db.models.sql.subqueries import UpdateQuery

from . import _core, _orm_contrib, _orm_expressions, _orm_native, _orm_postgres, _orm_root, _orm_schema, _orm_subqueries
from ._orm_eligibility import _FIELDS, _NODES, _ORDER_INPUTS, _SCALARS, _registered, _standard_sql, safe_value
from ._orm_hooks import constants, django_hooks

_MISSING = object()


class _UnsupportedOperand(Exception):
    pass


def assignment_snapshot(expression):
    """Keep speculative alias changes out of the caller's QuerySet graph."""
    try:
        return _snapshot(expression, {})
    except (_UnsupportedOperand, RecursionError):
        return None


def _snapshot(value, memo):
    cls = type(value)
    if type(cls) is not type or cls in _SCALARS:
        return value
    key = id(value)
    if key in memo:
        return memo[key]
    if cls is tuple:
        return tuple(_snapshot(item, memo) for item in value)
    if cls is list:
        items = memo[key] = []
        items.extend(_snapshot(item, memo) for item in value)
        return items
    if cls is dict:
        mapping = memo[key] = {}
        mapping.update((name, _snapshot(item, memo)) for name, item in value.items())
        return mapping
    if cls is Query:
        inputs = ("where", "select", "group_by", "annotations", "combined_queries", "order_by")
    elif cls is models.QuerySet:
        if _orm_subqueries.scalar_operand(value) is None:
            raise _UnsupportedOperand
        inputs = ("_query",)
    elif cls is models.Q:
        inputs = ("children",)
    elif cls in (models.expressions.DatabaseDefault, models.expressions.NegatedExpression):
        inputs = ("expression",)
    else:
        inputs = _ORDER_INPUTS.get(cls) or _orm_contrib.ordering_inputs(value)
        if not inputs:
            return value
    # QuerySet.__getstate__ evaluates the rows. Copy only checked Django
    # state and follow expression inputs, never a result cache or hints.
    clone = memo[key] = object.__new__(cls)
    data = vars(clone)
    data.update(vars(value))
    for name in inputs:
        if name in data:
            data[name] = _snapshot(data[name], memo)
    if cls is Query:
        # Query.clone() only copies the dictionary. bump_prefix() edits
        # each list in place, including aliases shared with sibling queries.
        tables = data.get("table_map")
        if type(tables) is not dict or any(
            type(name) is not str or type(aliases) is not list for name, aliases in tables.items()
        ):
            raise _UnsupportedOperand
        data["table_map"] = {table: aliases.copy() for table, aliases in tables.items()}
    return clone


def _compiler(query, compiler, *, resolved=False):
    return _core._OrmGuard(
        (
            constants(vars(pg), **{compiler.__name__: compiler}),
            constants(vars(query), compiler=compiler.__name__),
            *django_hooks((Options,), ("get_field",)).values(),
            *django_hooks(
                (compiler,),
                (
                    "__init__",
                    "as_sql",
                    "as_postgresql",
                    "get_converters",
                    "apply_converters",
                    "compile",
                    "prepare_value",
                    "pre_save_val",
                    "assemble_as_sql",
                    "field_as_sql",
                    "quote_name_unless_alias",
                    "quote_name",
                    "pre_sql_setup",
                    "single_alias",
                    "_as_sql",
                ),
            ).values(),
            # A resolved statement has already run the write builder. A
            # joined write can still create a private SELECT at compile time.
            *django_hooks(
                (Query if resolved else query,),
                ("_setup_query", "add_update_values", "add_update_fields", "clear_select_clause"),
            ).values(),
            *django_hooks(
                (query,),
                (
                    "__init__",
                    "insert_values",
                    "chain",
                    "get_compiler",
                    "add_filter",
                    "get_meta",
                    "clone",
                    "bump_prefix",
                    "clear_ordering",
                    "set_annotation_mask",
                    "set_extra_mask",
                    "resolve_expression",
                    "change_aliases",
                ),
            ).values(),
        )
    )


_INSERT = _compiler(InsertQuery, pg.SQLInsertCompiler)
_UPDATE = _compiler(UpdateQuery, pg.SQLUpdateCompiler)
_DELETE = _compiler(DeleteQuery, pg.SQLDeleteCompiler)
_RETURNING = _core._OrmGuard(
    (
        constants(vars(pg), SQLInsertCompiler=pg.SQLInsertCompiler),
        *django_hooks((pg.SQLInsertCompiler,), ("get_converters", "apply_converters")).values(),
    )
)
_CASE = _core._OrmGuard(
    tuple(
        django_hooks(
            (Cast, models.Case, models.When, models.Value), ("as_sql", "as_postgresql", "resolve_expression")
        ).values()
    )
)
_OPS = frozenset(
    {
        "insert_statement",
        "modify_insert_params",
        "bulk_insert_sql",
        "return_insert_columns",
        "returning_columns",
        "on_conflict_suffix_sql",
        "validate_autopk_value",
        "pk_default_value",
        "adapt_json_value",
        "adapt_ipaddressfield_value",
        "binary_placeholder_sql",
        "get_binary_placeholder",
        "unification_cast_sql",
    }
)


# QuerySet.update() reads sql.UpdateQuery at call time. A fresh backend
# also imports its compiler module lazily. Check both bindings before
# either write compiler can bypass them, without importing on a cache hit.
_WRITE_BINDINGS = (
    constants(vars(django_query), sql=sql),
    constants(vars(sql), UpdateQuery=UpdateQuery, DeleteQuery=DeleteQuery),
    *_orm_postgres.COMPILER_MODULE,
)
_UPDATE_BINDINGS = _core._OrmGuard(_WRITE_BINDINGS)
_validated_operations = None


def _operations(cls):
    global _validated_operations
    cached = _validated_operations
    if cached is not None and cached[0] is cls:
        return cached[1]
    guard = _core._OrmGuard((*_WRITE_BINDINGS, *django_hooks((cls,), _OPS).values()))
    # Don't cache the absence of a stock method during a temporary override.
    if guard.unchanged():
        _validated_operations = cls, guard
    return guard


_RESOLVED_COMPILERS = {
    pg.SQLInsertCompiler: _INSERT,
    pg.SQLUpdateCompiler: _compiler(UpdateQuery, pg.SQLUpdateCompiler, resolved=True),
    pg.SQLDeleteCompiler: _compiler(DeleteQuery, pg.SQLDeleteCompiler, resolved=True),
}
_ASSIGNMENT_TYPES = (
    models.Case,
    models.When,
    models.ExpressionWrapper,
    models.Lookup,
    models.Func,
    models.expressions.RawSQL,
    models.Value,
    models.Subquery,
    models.Window,
    models.F,
    Col,
    CombinedExpression,
    OrderBy,
)
_RESOLVED_ASSIGNMENTS = _core._OrmGuard(
    tuple(
        django_hooks(
            (cls for cls in _NODES if issubclass(cls, _ASSIGNMENT_TYPES)),
            ("resolve_expression", "copy", "get_source_expressions", "set_source_expressions", "__repr__", "__str__"),
        ).values()
    )
)
# These are the only implicit field classes for a native Value or
# CombinedExpression. The schema checks every table field and FK target.
_UPDATE_OUTPUTS = (
    models.BooleanField,
    models.CharField,
    models.IntegerField,
    models.PositiveIntegerField,
    models.DecimalField,
    models.FloatField,
)
# Value._resolve_output_field() looks these up on its live fields module.
_VALUE_FIELDS = (
    constants(vars(expressions), fields=fields),
    constants(vars(fields), **{cls.__name__: cls for cls in _UPDATE_OUTPUTS}),
)
_RESOLVED_FIELD_HOOKS = _core._OrmGuard(
    (*_VALUE_FIELDS, *django_hooks(_FIELDS, _orm_schema.PREPARATION_METHODS).values())
)
_UPDATE_FIELD_HOOKS = _core._OrmGuard(
    (
        *_VALUE_FIELDS,
        *django_hooks(
            _UPDATE_OUTPUTS, ("__init__", "__new__", "__getattribute__", *_orm_schema.PREPARATION_METHODS)
        ).values(),
    )
)


def standard_update() -> bool:
    """Validate the query and expression hooks before resolving a routed UPDATE."""
    return (
        _UPDATE_BINDINGS.unchanged()
        and _UPDATE.unchanged()
        and _RESOLVED_ASSIGNMENTS.unchanged()
        and _RESOLVED_FIELD_HOOKS.unchanged()
    )


def resolved_supported(compiler):
    """Preserve the compiler and field hooks of an existing, eligible Django write."""
    guard = _RESOLVED_COMPILERS.get(type(compiler))
    connection = compiler.connection
    if (
        guard is None
        or not guard.unchanged()
        or not _OPS.isdisjoint(vars(connection.ops))
        or not _operations(type(connection.ops)).unchanged()
        or not _RESOLVED_FIELD_HOOKS.unchanged()
    ):
        return False
    flags = connection.features
    if type(compiler) is pg.SQLInsertCompiler:
        conflict = compiler.query.on_conflict
        return (
            _RESOLVED_ASSIGNMENTS.unchanged()
            and (conflict is None or conflict is OnConflict.IGNORE or conflict is OnConflict.UPDATE)
            and flags.has_bulk_insert
            and flags.can_return_columns_from_insert
            and flags.can_return_rows_from_bulk_insert
            and flags.supports_default_keyword_in_insert
            and flags.supports_default_keyword_in_bulk_insert
        )
    # Joined writes introduce a new pk__in lookup, even when the original
    # predicate didn't contain one. A registered replacement must see it.
    if len(compiler.query.alias_map) > 1:
        lookup = _registered(compiler.query.model._meta.pk, "in")
        if (lookup is not In and lookup is not RelatedIn and lookup is not TupleIn) or not _standard_sql(lookup, set()):
            return False
    if type(compiler) is pg.SQLDeleteCompiler:
        return "single_alias" not in vars(compiler) and flags.delete_can_self_reference_subquery
    return _RESOLVED_ASSIGNMENTS.unchanged() and flags.update_can_self_select


def _adapters(schema, plan, wrapper, compiler, *, checked=False):
    lookups = plan.lookups()
    adapters = _orm_postgres.integer_adapters(wrapper, lookups)
    if (
        adapters is None
        or not compiler.unchanged()
        or not _OPS.isdisjoint(vars(wrapper.ops))
        or not _operations(type(wrapper.ops)).unchanged()
        or not schema.names
        or schema.write_checks is None
        or (not checked and not schema.accepts(lookups))
        or not schema.write_checks.unchanged()
    ):
        return None
    return adapters


def returning_rows(model, wrapper, rows, compiler):
    """Apply converters in RETURNING order, retaining the single-key fast path."""
    opts = model._meta
    if compiler is not None and len(compiler.returning_fields) > 1:
        columns = [field.get_col(opts.db_table) for field in compiler.returning_fields]
        converters = compiler.get_converters(columns)
        return compiler.apply_converters(rows, converters) if converters else rows
    column = opts.pk.get_col(opts.db_table)
    if compiler is None and _RETURNING.unchanged():
        # Keep both sets of converters live, including changes made in flight.
        backend = wrapper.ops.get_db_converters(column)
        fields = column.get_db_converters(wrapper)
        if not backend and not fields:
            return rows
        converters = {0: (backend + fields, column)}
    else:
        converters = None
    if compiler is None:
        compiler = InsertQuery(model).get_compiler(using=wrapper.alias)
    if converters is None:
        converters = compiler.get_converters([column])
    return compiler.apply_converters(rows, converters) if converters else rows


def _target(qs, wrapper, filters, compiler):
    """Compile the routed query, intersecting any extra PK restriction."""
    if not _orm_native.enabled:
        return None
    checked = False
    state = _orm_native.pending(qs)
    if state is None and type(qs) is models.QuerySet and qs._for_write is True and type(qs._query) is Query:
        # Django chains a private write query. Read any shared predicates
        # afresh after routing and never replace the caller's mutable Query.
        state = _orm_native._branch(qs)
        if state is None:
            state = _orm_native.filtered_plan(qs, "write")
            # Only these already-resolved lookups have been checked. An
            # additional batch restriction needs the current PK lookup.
            checked = filters is None
    if (
        state is None
        or state.subqueries
        or type(state.schema) is not _orm_schema.Schema
        or "get_field" in vars(qs.model._meta)
    ):
        return None
    plan = state.plan
    if filters is not None:
        if not _orm_root.standard_filter():
            return None
        args, kwargs = ((filters,), {}) if type(filters) is models.Q else ((), filters)
        if (plan := plan.filter(models.Q, args, kwargs, False)) is None:
            return None
    adapters = _adapters(state.schema, plan, wrapper, compiler, checked=checked)
    return (plan, adapters, state.schema) if adapters is not None else None


def _ordinary(field):
    return (
        type(field) in _orm_schema.WRITE_FIELDS
        and not field.generated
        and not hasattr(field, "get_placeholder_sql")
        and not hasattr(field, "get_placeholder")
    )


def _literal(value):
    cls = type(value)
    if value is None or cls is str or cls is bool or cls is int or cls is float:
        return True
    if cls is models.F or cls is models.Value or cls is CombinedExpression:
        return False
    return safe_value(value) and not hasattr(value, "resolve_expression")


def _local(expr, fields, schema):
    # Django resolves every F() before preparing literal values. In particular,
    # a missing or joined field must raise before an invalid literal does.
    if expr[0] == "F":
        name = schema._pk.name if expr[1] == "pk" else expr[1]
        return name in schema.write_fields and fields.get(name) is schema.write_fields[name]
    if expr[0] == "V":
        return True
    return _local(expr[1], fields, schema) and _local(expr[2], fields, schema)


def compile_insert(model, fields, items, wrapper, options):
    """Use VALUES for one row and PostgreSQL UNNEST arrays for multiple rows."""
    if (
        not _orm_native.enabled
        or not fields
        or not items
        or not (schema := _orm_schema.schema_for(model))
        or model.__getattribute__ is not object.__getattribute__
        or not wrapper.features.can_return_columns_from_insert
        or not wrapper.features.can_return_rows_from_bulk_insert
        or not wrapper.features.has_bulk_insert
        or _adapters(schema, schema.plan, wrapper, _INSERT) is None
    ):
        return None
    names = []
    types = []
    for field in fields:
        name = field.attname
        if not _ordinary(field) or type(vars(model).get(name)) is not type(field).descriptor_class:
            return None
        for obj in items:
            if not _literal(vars(obj).get(name, _MISSING)):
                return None
        names.append(name)
        if len(items) > 1:
            if type(ty := field.db_type(wrapper)) is not str:
                return None
            types.append(ty)
    conflict = options.get("on_conflict")
    unique = updates = ()
    if conflict is OnConflict.IGNORE:
        mode = "ignore"
    elif conflict is OnConflict.UPDATE:
        mode = "update"
        unique = [field.attname for field in options["unique_fields"]]
        updates = [field.attname for field in options["update_fields"]]
    else:
        mode = "insert"
    sql = schema.plan.compile_insert(names, types, mode, unique, updates)
    if sql is None:
        return None
    # Run pre_save exactly once, after deciding to use this compiler.
    if len(items) == 1:
        params = tuple(field.get_db_prep_save(field.pre_save(items[0], True), connection=wrapper) for field in fields)
    elif django.VERSION < (6, 0):
        # Django 5.2 still calls pre_save row by row, before transposing.
        rows = (
            [field.get_db_prep_save(field.pre_save(obj, True), connection=wrapper) for field in fields] for obj in items
        )
        params = tuple(map(list, zip(*rows, strict=True)))
    else:
        columns = []
        for field in fields:
            prepare, pre_save = field.get_db_prep_save, field.pre_save
            columns.append([prepare(pre_save(obj, True), connection=wrapper) for obj in items])
        params = tuple(columns)
    return sql, params


def compile_update(qs, wrapper, values, *, filters=None):
    """Prepare literal assignments with their Django fields and compile local expressions."""
    target = _target(qs, wrapper, filters, _UPDATE)
    if target is None:
        return None
    plan, adapters, schema = target
    assignments = []
    checked = False
    fields = qs.model._meta._forward_fields_map
    if type(fields) is not dict:
        return None
    for name, value in values.items():
        field = fields.get(name)
        if field is None or schema.write_fields.get(name) is not field or not field.concrete or not _ordinary(field):
            return None
        if _literal(value):
            assignments.append((field, None, value))
        else:
            if not checked and (not _UPDATE_FIELD_HOOKS.unchanged() or not _orm_expressions.standard(wrapper)):
                return None
            checked = True
            if (expr := _orm_expressions._scalar(value, 0)) is None or not _local(expr, fields, schema):
                return None
            assignments.append((field, expr, None))
    # As in add_update_values(), validate all names before preparing the first value.
    prepared = [
        (field.attname, expr, field.get_db_prep_save(value, connection=wrapper) if expr is None else None)
        for field, expr, value in assignments
    ]
    return plan.compile_update(prepared, adapters)


def compile_bulk_update(qs, wrapper, items, fields, pks, keys):
    """Keep the original duplicate keys for CASE and deduplicate them only in the IN clause."""
    if not wrapper.features.requires_casted_case_in_updates or not _CASE.unchanged():
        return None
    target = _target(qs, wrapper, {"pk__in": pks}, _UPDATE)
    if target is None:
        return None
    plan, adapters, schema = target
    columns = {}
    for field in fields:
        if (
            not _ordinary(field)
            or type(vars(qs.model).get(field.attname)) is not type(field).descriptor_class
            or any(field.attname not in vars(obj) for obj in items)
            or type(ty := field.cast_db_type(wrapper)) is not str
        ):
            return None
        values = [vars(obj)[field.attname] for obj in items]
        expressions = None
        for i, value in enumerate(values):
            if _literal(value):
                continue
            if expressions is None:
                if not _orm_expressions.standard(wrapper):
                    return None
                expressions = [None] * len(values)
            if (expr := _orm_expressions._scalar(value, 0)) is None or not _local(
                expr, qs.model._meta._forward_fields_map, schema
            ):
                return None
            expressions[i] = expr
        columns[field.attname] = (field, ty, values, expressions)
    prepared = []
    for field, ty, values, expressions in columns.values():
        params = [
            field.get_db_prep_save(value, connection=wrapper) if expressions is None or expressions[i] is None else None
            for i, value in enumerate(values)
        ]
        prepared.append((field.attname, ty, params, expressions))
    return plan.compile_bulk_update(keys, prepared, adapters)


def compile_delete(qs, wrapper, *, filters=None):
    """Compile a fast delete after the collector has ruled out application callbacks."""
    target = _target(qs, wrapper, filters, _DELETE)
    if target is None:
        return None
    plan, adapters, _ = target
    return plan.compile_delete(adapters)
