"""Run assignment adapters on the Django worker that owns the compiler.

Only the field values are opaque to the renderer. Check the actual outer
query (including its WHERE tree), compiler, and column metadata before any
application code is called. The cursor bridge receives a finished statement.
"""

from __future__ import annotations

import asyncio
from copy import copy
from inspect import getattr_static
from types import FunctionType

from django import VERSION
from django.core.exceptions import FieldError
from django.db import models
from django.db.backends.postgresql.compiler import SQLInsertCompiler, SQLUpdateCompiler
from django.db.models.base import ModelBase
from django.db.models.constants import OnConflict
from django.db.models.expressions import DatabaseDefault
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.fields.reverse_related import ForeignObjectRel, OneToOneRel
from django.db.models.functions import Cast
from django.db.models.options import Options
from django.db.models.query_utils import DeferredAttribute
from django.db.models.sql import InsertQuery, Query, UpdateQuery
from django.db.models.sql.where import WhereNode

from . import _orm_extensions, _orm_native_writes, _orm_parent_writes
from ._orm_eligibility import (
    _FIELDS,
    _NODES,
    _TYPE_PARAMETERS,
    _field,
    _insert_model,
    _insert_operands,
    _scalar_base,
    can_compile,
    safe_value,
)
from ._orm_relations import _ASSIGNMENT_CHECKS, loaded_assignment

_MISSING = object()


def _literal(value):
    # Probing an application value with hasattr() can itself invoke a hook.
    # Expressions supplied by callers belong to the regular expression walk.
    return getattr_static(value, "resolve_expression", _MISSING) is _MISSING


def _parent_link(child, link):
    owner = vars(link).get("model")
    if owner is child:
        return True
    # Options.parents can retain the link on an abstract mixin even
    # though the concrete table contains its own copy of that field.
    if (
        type(owner) is not ModelBase
        or type(meta := vars(owner).get("_meta")) is not Options
        or meta.abstract is not True
        or not any(base is owner for base in child.__mro__[1:])
    ):
        return False
    for field in child._meta.local_fields:
        if (
            type(field) is models.OneToOneField
            and field.model is child
            and field.name == link.name
            and type(field.remote_field) is OneToOneRel
            and field.remote_field.model is link.remote_field.model
            and field.remote_field.parent_link is True
        ):
            return True
    return False


def _parent_insert(model, parent, fields):
    """Django saves a multi-table child by inserting its parent columns first."""
    if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
        return False
    table = vars(opts).get("concrete_model")
    if type(table) is not ModelBase or table is parent:
        return False
    # Follow only actual parent links, in method resolution order. Shared
    # ancestors in a diamond appear once, even when two paths reach them.
    ancestors = {table}
    for child in model.__mro__:
        if type(child) is not ModelBase or child not in ancestors:
            continue
        if child is parent:
            break
        if (
            type(options := vars(child).get("_meta")) is not Options
            or type(parents := vars(options).get("parents")) is not dict
        ):
            return False
        for base, link in parents.items():
            if (
                type(base) is not ModelBase
                or type(link) is not models.OneToOneField
                or type(rel := vars(link).get("remote_field")) is not OneToOneRel
                or vars(rel).get("parent_link") is not True
                or vars(rel).get("model") is not base
                or vars(rel).get("field") is not link
                or not _parent_link(child, link)
                or not any(owner is base for owner in child.__mro__[1:])
            ):
                return False
            ancestors.add(base)
    else:
        return False
    # Walk the actual descriptors without reading the instance. A subclass
    # can shadow an inherited column after the model was registered.
    for field in fields:
        descriptor = vars(parent).get(field.attname)
        if (
            (type(descriptor) is not DeferredAttribute and type(descriptor) is not ForeignKeyDeferredAttribute)
            or vars(descriptor).get("field") is not field
            or getattr_static(model, field.attname, _MISSING) is not descriptor
        ):
            return False
    return _insert_model(model, fields)


def _unsaved_row(obj):
    """Recognize a loaded, empty key without triggering a descriptor or a fetch."""
    model = type(obj)
    if (
        type(model) is not ModelBase
        or type(opts := vars(model).get("_meta")) is not Options
        or type(pk := vars(opts).get("pk"))
        not in (models.AutoField, models.BigAutoField, models.SmallAutoField, models.OneToOneField)
        or not _insert_model(model, (pk,))
        or getattr_static(obj, "_is_pk_set", None) is not models.Model._is_pk_set
        or getattr_static(obj, "_get_pk_val", None) is not models.Model._get_pk_val
        or getattr_static(obj, "__getattr__", _MISSING) is not _MISSING
    ):
        return False
    data = vars(obj)
    return type(data) is dict and "_meta" not in data and data.get(pk.attname, _MISSING) is None


def _expression_probe(query, value):
    """Check a stock expression without evaluating a lazy parameter or a QuerySet."""
    cls = type(value)
    if type(cls) is not type or (cls not in _NODES and cls not in (Query, models.QuerySet)):
        return None
    # Keep a single authorization for the actual scalar operand. Never make
    # QuerySet values generally safe in a binding or a RawSQL parameter.
    operands = _insert_operands(value)
    if operands is None:
        return None
    if safe_value(value, sql_only=True, _order_refs=operands):
        return value
    if operands:
        return None
    plan = _orm_extensions._SelectPlan(query)
    probe = plan.mask(value)
    if plan.literals and not plan.kinds and safe_value(probe, sql_only=True):
        return probe
    return None


def _objects(query, columns, expressions):
    fields = query.fields
    if (
        type(fields) not in (list, tuple)
        or type(query.objs) not in (list, tuple)
        or not query.objs
        or type(query.raw) is not bool
        or any(id(field) not in columns for field in fields)
        or not _insert_model(query.model, fields)
    ):
        return False
    for obj in query.objs:
        if type(obj) is not query.model:
            parent = query.model._meta.concrete_model
            if not _insert_model(type(obj), fields, concrete=parent) and not _parent_insert(type(obj), parent, fields):
                return False
        if type(data := vars(obj)) is not dict:
            return False
        for field in fields:
            value = data.get(field.attname, _MISSING)
            if value is _MISSING:
                # Django 6+ rejects an unsaved deferred field before any
                # fetch. Let the real pre_save() raise in column order.
                if (
                    VERSION >= (6, 0)
                    and type(obj) is query.model
                    and type(field) in _FIELDS
                    and type(field).pre_save is models.Field.pre_save
                    and type(descriptor := vars(query.model).get(field.attname)) is DeferredAttribute
                    and vars(descriptor).get("field") is field
                    and _unsaved_row(obj)
                ):
                    continue
                return False
            if type(value) is not DatabaseDefault and not _literal(value):
                probe = _expression_probe(query, value)
                if probe is None:
                    return False
                expressions.append(probe)
    return True


def _case_probe(field, expression):
    """Preflight the CAST/CASE produced by bulk_update without preparing values."""
    cls = type(field)
    if (
        type(cls) is not type
        or _scalar_base(cls, column=True) is None
        or cls.get_db_prep_save not in (models.Field.get_db_prep_save, models.JSONField.get_db_prep_save)
        or any(type(vars(field).get(name)) not in (type(None), int) for name in _TYPE_PARAMETERS)
        or getattr_static(field, "get_placeholder_sql", _MISSING) is not _MISSING
        or getattr_static(field, "get_placeholder", _MISSING) is not _MISSING
        or vars(expression).get("output_field") is not field
        or type(args := vars(expression).get("source_expressions")) is not list
        or len(args) != 1
        or type(original := args[0]) is not models.Case
        or vars(original).get("output_field") is not field
        or type(cases := vars(original).get("cases")) is not list
        or not cases
        or type(default := vars(original).get("default")) is not models.Value
        or vars(default).get("value") is not None
        or vars(default).get("output_field") is not None
    ):
        return None
    # The output type controls CAST and CASE unification. Value nodes
    # alone can call an application adapter. Replace their payloads and
    # field references in the speculative copy, keeping the original WHEREs.
    probe = copy(expression)
    case = copy(original)
    probe.source_expressions = [case]
    probe.output_field = case.output_field = None
    case.cases = []
    for branch in cases:
        if (
            type(branch) is not models.When
            or type(result := vars(branch).get("result")) is not models.Value
            or vars(result).get("output_field") is not field
            or vars(result).get("for_save") is not True
        ):
            return None
        item = copy(branch)
        item.result = copy(result)
        item.result.output_field = None
        item.result.value = None
        case.cases.append(item)
    if not safe_value(probe, sql_only=True):
        return None
    probe.output_field = case.output_field = field
    return probe


def _virtual_assignment(query, field, value):
    # Django 5.2 accepts a ForeignObject in add_update_values(). Although
    # the relation has no column, Model.prepare_database_save() runs first
    # and checks the entire PK, including each component of a compound key.
    # Django 6+ rejects non-concrete targets during query construction.
    if VERSION >= (6, 0) or type(field) is not models.ForeignObject:
        return False
    owner = query.model._meta.concrete_model
    attrs = vars(field)
    return (
        attrs.get("concrete") is False
        and attrs.get("column", _MISSING) is None
        and attrs.get("model") is owner
        and any(item is field for item in owner._meta.local_fields)
        and type(rel := attrs.get("remote_field")) is ForeignObjectRel
        and vars(rel).get("field") is field
        and vars(rel).get("model") is type(value)
        and getattr_static(rel, "get_related_field", _MISSING) is _MISSING
    )


def _assignments(query, columns, probes, *, inherited=False):
    if type(query.values) is not list or not query.values:
        return False
    for index, assignment in enumerate(query.values):
        if type(assignment) is not tuple or len(assignment) != 3:
            return False
        field, model, value = assignment
        if model is not None and model is not query.model and model is not query.model._meta.concrete_model:
            return False
        virtual = id(field) not in columns
        if virtual:
            if not _virtual_assignment(query, field, value):
                return False
        elif not _literal(value):
            if inherited:
                # The complete child assignment was checked before preparing
                # the key SELECT, including any nested locks. Keep the live
                # expression so PostgreSQL's typed placeholder is retained.
                if not _field(field, sql_only=True):
                    return False
                probes[index] = value
                continue
            # bulk_update can mix a CAST/CASE over custom values with a
            # normal arithmetic expression on a different column.
            probe = _case_probe(field, value) if type(value) is Cast else None
            if probe is None and (
                not _field(field, sql_only=True)
                or type(field).get_db_prep_save
                not in (models.Field.get_db_prep_save, models.JSONField.get_db_prep_save)
                or getattr_static(field, "get_placeholder_sql", _MISSING) is not _MISSING
                or getattr_static(field, "get_placeholder", _MISSING) is not _MISSING
                or (probe := _expression_probe(query, value)) is None
            ):
                return False
            probes[index] = probe
            continue
        if (
            not _literal(value)
            or getattr_static(value, "__getattr__", _MISSING) is not _MISSING
            or type(getattr_static(value, "__getattribute__", None)) is FunctionType
        ):
            return False
        prepare = getattr_static(value, "prepare_database_save", _MISSING)
        if prepare is _MISSING:
            if virtual:
                return False
            continue
        if (
            type(type(value)) is not ModelBase
            or prepare is not models.Model.prepare_database_save
            or not _ASSIGNMENT_CHECKS.unchanged()
        ):
            return False
        if virtual:
            # Validation only. The unmodified model method rejects an
            # unsaved key or a relation without a single target field.
            probes[index] = None
            continue
        if type(field) in _FIELDS and field.remote_field is None:
            # Django rejects model instances for scalar columns, even
            # when they have an otherwise usable primary key.
            continue
        if not (
            type(field) in (models.ForeignKey, models.OneToOneField)
            and type(value) is field.remote_field.model
            and (_unsaved_row(value) or (inherited and loaded_assignment(field, value) is not None))
        ):
            return False
    return True


def _columns(model):
    return {
        id(field)
        for field in model._meta.concrete_model._meta.local_fields
        if object.__getattribute__(field, "__dict__").get("concrete") is True
    }


def _suffix_fields(compiler, query, columns):
    def local(fields):
        return type(fields) in (list, tuple) and all(id(field) in columns for field in fields)

    returning = vars(compiler).get("returning_fields")
    if returning is not None and not local(returning):
        return False
    if type(query) is InsertQuery:
        return (
            (
                query.on_conflict is None
                or query.on_conflict is OnConflict.IGNORE
                or query.on_conflict is OnConflict.UPDATE
            )
            and local(query.update_fields)
            and local(query.unique_fields)
        )
    return True


def worker_query(compiler):
    """Return a checked source for literal assignments on a synchronous worker."""
    if asyncio._get_running_loop() is not None:
        return None
    insert = type(compiler) is SQLInsertCompiler
    if not insert and type(compiler) is not SQLUpdateCompiler:
        return None
    query = compiler.query
    if type(query) is not (InsertQuery if insert else UpdateQuery):
        return None
    trusted = copy(compiler)
    trusted.query = copy(query)
    # RETURNING and ON CONFLICT use only column identifiers, never their
    # input adapters. Django owns conversion of the returned row.
    trusted.returning_fields = None
    inherited = False
    if insert:
        trusted.query.fields = ()
        trusted.query.objs = ()
        trusted.query.update_fields = ()
        trusted.query.unique_fields = ()
    elif type(query.related_updates) is not dict:
        return None
    elif query.related_updates:
        inherited = True
        trusted.query.related_updates = {}
    else:
        trusted.query.values = []
    # Inherited updates run their key SELECT on this worker. Its compiler
    # checks the real connection's lock state before either table is written.
    if not can_compile(trusted, leased=inherited) or not _orm_native_writes.resolved_supported(compiler):
        return None
    columns = _columns(query.model)
    if not _suffix_fields(compiler, query, columns):
        return None
    expressions = []
    probes = {}
    if inherited:
        source = _orm_parent_writes.worker_query(compiler)
        if source is None or (source.values and not _assignments(source, columns, probes, inherited=True)):
            return None
    else:
        if not (_objects(query, columns, expressions) if insert else _assignments(query, columns, probes)):
            return None
        source = copy(query)
    source._bolt_adapters = _Adapters
    source._bolt_insert_expressions = expressions
    source._bolt_updates = probes
    return source


def _prepare(compiler, field, obj):
    query = compiler.query
    value = getattr(obj, field.attname) if query.raw else field.pre_save(obj, add=True)
    if VERSION >= (6, 1) and isinstance(value, DatabaseDefault):
        return value
    # A field hook can produce an expression even for a literal input.
    # Validation and resolution must happen only after pre_save(), in order.
    if hasattr(value, "resolve_expression"):
        value = value.resolve_expression(query, allow_joins=False, for_save=True)
        if value.contains_column_references:
            raise ValueError(
                f'Failed to insert expression "{value}" on {field}. '
                "F() expressions can only be used to update, not to insert."
            )
        if value.contains_aggregate:
            raise FieldError(f"Aggregate functions are not allowed in this query ({field.name}={value!r}).")
        if value.contains_over_clause:
            raise FieldError(f"Window expressions are not allowed in this query ({field.name}={value!r}).")
    return field.get_db_prep_save(value, connection=compiler.connection)


def _expression(compiler, value):
    if type(value) is DatabaseDefault:
        return "DEFAULT", ()
    hook = getattr(value, "as_postgresql", None) or value.as_sql
    return hook(compiler, compiler.connection)


class _Adapters:
    """Only run user hooks after Rust has checked the entire statement."""

    @staticmethod
    def joined_where(compiler):
        # SQLUpdateCompiler moves joins into a key subquery before invoking
        # placeholders. A filter added by a hook belongs outside that SELECT,
        # especially if the inner query ranks rows or uses DISTINCT ON.
        return _orm_parent_writes.joined_where(compiler.query)

    @staticmethod
    def condition(compiler, model):
        query = compiler.query
        if type(query) is UpdateQuery and query.model is model and type(query.where) is WhereNode:
            if safe_value(query.where, sql_only=True):
                return query.where
            # A placeholder may add an application lookup. Use the same
            # opaque worker leaf as SELECT, with a checked outer predicate.
            source = _orm_extensions._plan(query)
            if source is not None:
                plan = source._bolt_projections
                if not plan.kinds and safe_value(plan.preview.where, sql_only=True):
                    return source.where
        # The application already ran. Declining now would replay its
        # effects, and using the preview could change which rows get saved.
        raise ValueError("A field hook changed the UPDATE predicate to an unsupported expression.")

    @staticmethod
    def changed_assignment(compiler, model, assignment):
        # A placeholder can append or replace a later assignment in the
        # live list. Check only that new entry, before invoking its adapter.
        if type(compiler.query) is UpdateQuery and compiler.query.model is model:
            query = copy(compiler.query)
            query.values = [assignment]
            probes = {}
            if _assignments(query, _columns(model), probes):
                return probes.get(0) is not None
        raise ValueError("A field hook introduced an unsupported UPDATE assignment.")

    @staticmethod
    def suffix(compiler, source):
        # Placeholders can mutate the compiler's options. Recheck the live
        # fields before rendering the ON CONFLICT and RETURNING clauses.
        query = compiler.query
        if (
            type(query) is type(source)
            and query.model is source.model
            and _suffix_fields(compiler, query, _columns(source.model))
        ):
            return query
        raise ValueError("A field hook introduced unsupported write options.")

    @staticmethod
    def expression_probe(compiler, value):
        # An application field may replace a later input or manufacture a
        # new expression during pre_save(). Pass the inert form to Rust so
        # checking support cannot evaluate a lazy parameter.
        return _expression_probe(compiler.query, value)

    @staticmethod
    def prepare(compiler):
        query = compiler.query
        fields = list(query.fields)
        if VERSION < (6, 0):
            # Django 5.2 prepares in row order.
            columns = [[] for _ in fields]
            for obj in query.objs:
                for field, values in zip(fields, columns, strict=True):
                    values.append(_prepare(compiler, field, obj))
            return list(enumerate(columns))
        columns = []
        remaining = len(fields)
        for index, field in enumerate(fields):
            values = [_prepare(compiler, field, obj) for obj in query.objs]
            if field.has_db_default() and remaining > 1 and all(isinstance(v, DatabaseDefault) for v in values):
                remaining -= 1
            else:
                columns.append((index, values))
        return columns

    @staticmethod
    def insert(compiler, field, value, hook=_MISSING):
        if hook is _MISSING:
            hook = getattr(field, "get_placeholder_sql" if VERSION >= (6, 1) else "get_placeholder", None)
        if VERSION >= (6, 1):
            if hook is not None:
                sql, params = hook(value, compiler, compiler.connection)
                return sql, params
        elif hook is not None and not hasattr(value, "as_sql"):
            return hook(value, compiler, compiler.connection), (value,)
        sql, params = _expression(compiler, value)
        return sql, params

    @staticmethod
    def update(compiler, field, value):
        if type(type(value)) is ModelBase:
            # Validation can format the instance with an application __str__.
            # Only do that after every assignment was accepted, on the worker.
            if field.remote_field is None:
                raise TypeError(
                    f"Tried to update field {field} with a model instance, {value!r}. "
                    f"Use a value compatible with {type(field).__name__}."
                )
            value = value.prepare_database_save(field)
        value = field.get_db_prep_save(value, connection=compiler.connection)
        if VERSION >= (6, 1):
            column = field.column
            if (hook := getattr(field, "get_placeholder_sql", None)) is not None:
                sql, params = hook(value, compiler, compiler.connection)
            elif hasattr(value, "as_sql"):
                sql, params = _expression(compiler, value)
            else:
                sql, params = "%s", (value,)
            return sql, params, column
        placeholder = (
            field.get_placeholder(value, compiler, compiler.connection) if hasattr(field, "get_placeholder") else "%s"
        )
        column = field.column
        if hasattr(value, "as_sql"):
            sql, params = _expression(compiler, value)
            return placeholder % sql, params, column
        return ("NULL", (), column) if value is None else (placeholder, (value,), column)
