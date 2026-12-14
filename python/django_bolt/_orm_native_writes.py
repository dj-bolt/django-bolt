"""Compile PostgreSQL writes after Django authorizes the operation.

A miss leaves the operation with Django before the first statement is sent.
The Rust compiler resolves every identifier through a validated model schema.
"""

from __future__ import annotations

from functools import lru_cache

import django
from django.db import models
from django.db.backends.postgresql import compiler as pg
from django.db.models.constants import OnConflict
from django.db.models.functions import Cast
from django.db.models.options import Options
from django.db.models.sql import DeleteQuery, InsertQuery, UpdateQuery

from . import _core, _orm_expressions, _orm_native, _orm_postgres, _orm_schema
from ._orm_eligibility import safe_value
from ._orm_hooks import constants, django_hooks

# A readable column can still have file, JSON, or other save-time behavior.
# Keep this set independent of the read schema, including F() sources.
_FIELDS = frozenset(
    {
        models.SmallIntegerField,
        models.IntegerField,
        models.BigIntegerField,
        models.SmallAutoField,
        models.AutoField,
        models.BigAutoField,
        models.PositiveSmallIntegerField,
        models.PositiveIntegerField,
        models.PositiveBigIntegerField,
        models.DateField,
        models.DateTimeField,
        models.TimeField,
        models.DurationField,
        models.UUIDField,
        models.DecimalField,
        models.BooleanField,
        models.FloatField,
        models.CharField,
        models.TextField,
        models.SlugField,
        models.EmailField,
        models.URLField,
        models.FilePathField,
        models.ForeignKey,
        models.OneToOneField,
    }
)
_COMPILERS = (pg.SQLInsertCompiler, pg.SQLDeleteCompiler, pg.SQLUpdateCompiler)
_WRITES = _core._OrmGuard(
    (
        constants(vars(pg), **{cls.__name__: cls for cls in _COMPILERS}),
        constants(vars(InsertQuery), compiler="SQLInsertCompiler"),
        constants(vars(UpdateQuery), compiler="SQLUpdateCompiler"),
        constants(vars(DeleteQuery), compiler="SQLDeleteCompiler"),
        *django_hooks((Options,), ("get_field",)).values(),
        *django_hooks(
            _COMPILERS,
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
                "_as_sql",
            ),
        ).values(),
        *django_hooks(
            (InsertQuery, UpdateQuery, DeleteQuery),
            (
                "__init__",
                "add_update_values",
                "add_update_fields",
                "insert_values",
                "get_compiler",
                "add_filter",
                "get_meta",
            ),
        ).values(),
        *django_hooks(
            _FIELDS,
            (
                "get_db_prep_save",
                "pre_save",
                "get_placeholder",
                "get_placeholder_sql",
                "db_type",
                "cast_db_type",
                "db_type_parameters",
                "rel_db_type",
            ),
        ).values(),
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
        "bulk_insert_sql",
        "return_insert_columns",
        "returning_columns",
        "on_conflict_suffix_sql",
        "validate_autopk_value",
        "unification_cast_sql",
    }
)


@lru_cache(maxsize=1)
def _operations(cls):
    return _core._OrmGuard(tuple(django_hooks((cls,), _OPS).values()))


def _adapters(schema, plan, wrapper):
    lookups = plan.lookups()
    adapters = _orm_postgres.integer_adapters(wrapper, lookups)
    if (
        adapters is None
        or not _WRITES.unchanged()
        or not _OPS.isdisjoint(vars(wrapper.ops))
        or not _operations(type(wrapper.ops)).unchanged()
        or not schema.names
        or any(cls not in _FIELDS for _, cls, _, _ in schema._fields)
        or any(cls not in _FIELDS for _, _, cls in schema._targets.values())
        or not schema.accepts(lookups)
    ):
        return None
    return adapters


def plain_returning(model, wrapper):
    """A converter can be installed while an INSERT is in flight."""
    schema = _orm_schema.schema_for(model)
    return schema is not None and _adapters(schema, schema.plan, wrapper) is not None


def _target(qs, wrapper, filters):
    """Accept only a pending local query. The caller supplies any extra PK restriction."""
    state = _orm_native.pending(qs)
    if state is None or type(state.schema) is not _orm_schema.Schema or not _orm_native.enabled:
        return None
    plan = state.plan
    if filters is not None and (plan := plan.filter(models.Q, (), filters, False)) is None:
        return None
    adapters = _adapters(state.schema, plan, wrapper)
    return (plan, adapters) if adapters is not None else None


def _ordinary(field):
    return (
        type(field) in _FIELDS
        and not field.generated
        and not hasattr(field, "get_placeholder_sql")
        and not hasattr(field, "get_placeholder")
    )


def _literal(value):
    return safe_value(value) and not hasattr(value, "resolve_expression")


def _expression(value, wrapper):
    if _orm_expressions.standard(wrapper):
        return _orm_expressions.scalar(value)
    return None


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
        or _adapters(schema, schema.plan, wrapper) is None
    ):
        return None
    names = []
    types = []
    for field in fields:
        name = field.attname
        if not _ordinary(field) or type(vars(model).get(name)) is not type(field).descriptor_class:
            return None
        if any(name not in vars(obj) or not _literal(vars(obj)[name]) for obj in items):
            return None
        names.append(name)
        if len(items) > 1:
            if type(ty := field.db_type(wrapper)) is not str:
                return None
            types.append(ty)
    conflict = options.get("on_conflict")
    if conflict is OnConflict.IGNORE:
        mode = "ignore"
    elif conflict is OnConflict.UPDATE:
        mode = "update"
    else:
        mode = "insert"
    unique = [field.attname for field in options.get("unique_fields") or ()]
    updates = [field.attname for field in options.get("update_fields") or ()]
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
        params = tuple(
            [field.get_db_prep_save(field.pre_save(obj, True), connection=wrapper) for obj in items] for field in fields
        )
    return sql, params


def compile_update(qs, wrapper, values, *, filters=None):
    """Prepare literal assignments with their Django fields and compile local expressions."""
    target = _target(qs, wrapper, filters)
    if target is None:
        return None
    plan, adapters = target
    assignments = []
    fields = qs.model._meta._forward_fields_map
    for name, value in values.items():
        field = fields.get(name)
        if field is None or not field.concrete or not _ordinary(field):
            return None
        if _literal(value):
            assignments.append((field, None, value))
        elif (expr := _expression(value, wrapper)) is not None:
            assignments.append((field, expr, None))
        else:
            return None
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
    target = _target(qs, wrapper, {"pk__in": pks})
    if target is None:
        return None
    plan, adapters = target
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
            if (expr := _expression(value, wrapper)) is None:
                return None
            if expressions is None:
                expressions = [None] * len(values)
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
    target = _target(qs, wrapper, filters)
    if target is None:
        return None
    plan, adapters = target
    return plan.compile_delete(adapters)
