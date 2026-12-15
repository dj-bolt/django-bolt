"""Recognize statements Django can compile on an event loop.

Inspect stored values instead of calling expression methods. Even
get_source_expressions() can run user code. Do not cache a decision about
a mutable query, field, or model.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from types import FunctionType, GetSetDescriptorType, NoneType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from django.db import models
from django.db.backends.postgresql import compiler as pg
from django.db.models import aggregates, expressions, fields, functions, lookups
from django.db.models.base import ModelBase
from django.db.models.constants import OnConflict
from django.db.models.fields import related_lookups, tuple_lookups
from django.db.models.fields.proxy import OrderWrt
from django.db.models.fields.related_descriptors import ReverseOneToOneDescriptor
from django.db.models.fields.reverse_related import ForeignObjectRel, ManyToOneRel, OneToOneRel
from django.db.models.options import Options
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import ExplainInfo, Query
from django.db.models.sql.subqueries import AggregateQuery, DeleteQuery, InsertQuery, UpdateQuery
from django.db.models.sql.where import ExtraWhere, NothingNode, WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_contrib
from ._orm_hooks import _native, constants, custom_scalar, django_hooks, standard_q

_COMPILERS = {
    Query: pg.SQLCompiler,
    AggregateQuery: pg.SQLAggregateCompiler,
    DeleteQuery: pg.SQLDeleteCompiler,
    InsertQuery: pg.SQLInsertCompiler,
    UpdateQuery: pg.SQLUpdateCompiler,
}
_CONTAINERS = {dict, set, frozenset, list, tuple}
_SCALARS = {str, int, bool, float, bytes, NoneType, bytearray, memoryview, Decimal, UUID}
_SCALARS.update((dt.date, dt.timedelta, dt.timezone, ZoneInfo))
_RELATIONS = (models.ForeignKey, models.OneToOneField, models.ForeignObject)
_FIELDS = {
    cls
    for cls in vars(fields).values()
    if type(cls) is type and issubclass(cls, models.Field) and cls.__module__ == fields.__name__
}
_FIELDS.add(models.JSONField)
_GENERATED_OUTPUTS = frozenset(_FIELDS)
_FILE_FIELDS = (models.FileField, models.ImageField)
_FIELDS.update(
    (models.AutoField, models.GeneratedField, models.CompositePrimaryKey, OrderWrt, *_FILE_FIELDS, *_RELATIONS)
)
_NODES = {
    cls
    for module in (expressions, aggregates, functions, lookups, related_lookups, tuple_lookups)
    for cls in vars(module).values()
    if type(cls) is type
    and issubclass(cls, (expressions.BaseExpression, models.F))
    and cls.__module__.startswith("django.db.models.")
}
_NODES.update((models.Q, WhereNode, NothingNode, ExtraWhere, BaseTable, Join, models.FilteredRelation))
_NODES.difference_update(_COMPILERS)


def _hooks(classes):
    return frozenset(
        name for cls in classes for base in cls.__mro__ for name, item in vars(base).items() if callable(item)
    )


_FIELD_HOOKS = _hooks(_FIELDS) | {"get_placeholder", "get_placeholder_sql", "get_lookups", "get_class_lookups"}
_COLUMN_HOOKS = _hooks((expressions.Col, expressions.ColPairs)) | {"as_postgresql"}
_COMPILER_HOOKS = _hooks(_COMPILERS.values())
_PRE_SAVE = {cls: cls.pre_save for cls in _FIELDS}
_LOOKUP_HOOKS = frozenset({"get_lookup", "_get_lookup", "get_lookups", "get_class_lookups", "get_instance_lookups"})
_REFERENCES = {cls for cls in _NODES if issubclass(cls, models.F)}
_LOOKUPS = {cls for cls in _NODES if issubclass(cls, lookups.Lookup)}


def _django_converter(value):
    # Cloned queries share annotations. After the first evaluation Django
    # stores its no-op or a freshly created numeric converter on each one.
    # Recognize the factory's own functions without calling the property
    # again (which could ask an application field for its internal type).
    if type(value) is not FunctionType or value.__globals__ is not vars(expressions):
        return False
    attrs = vars(expressions.BaseExpression)
    noop = attrs.get("_convert_value_noop")
    if type(noop) is staticmethod and value is noop.__func__:
        return True
    factory = attrs.get("convert_value")
    return (
        type(factory) is cached_property
        and _native(factory.func) is not None
        and any(value.__code__ is code for code in factory.func.__code__.co_consts)
    )


# Django permits adding as_postgresql to an expression class. Keep live
# class dictionaries so we can detect later changes without binding hooks.
_SQL = {
    cls: tuple(
        (attrs, _native(attrs.get("as_sql")), _native(attrs.get("as_postgresql")))
        for attrs in map(vars, cls.__mro__[:-1])
    )
    for cls in _NODES.union(_COMPILERS, _COMPILERS.values())
}


def _standard_sql(cls, seen) -> bool:
    if cls in seen:
        return True
    seen.add(cls)
    for attrs, sql, vendor in _SQL[cls]:
        if ("as_sql" in attrs and attrs.get("as_sql") is not sql) or (
            "as_postgresql" in attrs and attrs.get("as_postgresql") is not vendor
        ):
            return False
    return True


def _column(opts, name, parents=()):
    """Find a forward field without asking Django to resolve application fields."""
    if name is None:
        return opts.pk
    if type(name) is not str:
        return None
    if (columns := vars(opts).get("_forward_fields_map")) is not None:
        return columns.get(name) if type(columns) is dict else None
    for field in opts.local_fields:
        cls = type(field)
        if cls is not models.AutoField and (type(cls) is not type or cls not in _FIELDS):
            return None
        if name in (field.name, field.attname):
            return field
    # Match inherited names even before Django builds _forward_fields_map.
    # Let Django resolve ambiguous paths through multiple concrete parents.
    if type(opts.parents) is dict and len(opts.parents) == 1 and id(opts) not in parents:
        parent = next(iter(opts.parents))
        if type(parent) is ModelBase and type(base := vars(parent).get("_meta")) is Options:
            return _column(base, name, (*parents, id(opts)))
    return None


_PG_FIELD_HOOKS = (
    "__getattribute__",
    "__getattr__",
    "get_col",
    "cached_col",
    "get_transform",
    "get_lookup",
    "db_type_parameters",
    "db_type",
    "cast_db_type",
    "get_internal_type",
    "get_placeholder",
    "get_placeholder_sql",
    "get_prep_value",
    "get_db_prep_value",
    "get_db_prep_save",
    "select_format",
    "from_db_value",
)
_ARRAY_FIELD_HOOKS = (*_PG_FIELD_HOOKS, "base_field", "size", "db_collation")
_TYPE_PARAMETERS = ("max_length", "max_digits", "decimal_places")
_ARRAY_BASES = {
    cls: _core._OrmGuard(tuple(django_hooks((cls,), (*_PG_FIELD_HOOKS, *_TYPE_PARAMETERS)).values()))
    for cls in _GENERATED_OUTPUTS
    if cls is not models.JSONField
}


def _postgres_field(field, path):
    """Only compile resolved columns. Django's original thread still converts their results."""
    cls = type(field)
    if not _orm_contrib.standard(cls, "fields.array", ("ArrayField",), _ARRAY_FIELD_HOOKS):
        return _orm_contrib.standard(cls, "fields.hstore", ("HStoreField",), _PG_FIELD_HOOKS) or _orm_contrib.standard(
            cls, "search", ("SearchVectorField", "SearchQueryField"), _PG_FIELD_HOOKS
        )
    if id(field) in path:
        return False
    data = vars(field)
    if (
        type(data) is not dict
        or type(data.get("size")) not in (NoneType, int)
        or type(data.get("db_collation")) not in (NoneType, str)
    ):
        return False
    base = data.get("base_field")
    if type(type(base)) is not type:
        return False
    if type(base) not in _FIELDS:
        return _field(base, (*path, id(field)), sql_only=True)
    guard = _ARRAY_BASES.get(type(base))
    if guard is None or not guard.unchanged() or not _field(base):
        return False
    # Django interpolates these values into the PostgreSQL cast.
    data = vars(base)
    return all(type(data.get(name)) in (NoneType, int) for name in _TYPE_PARAMETERS)


def _field(field, path=(), *, sql_only=False) -> bool:
    cls = type(field)
    if (
        cls is not models.AutoField
        and (type(cls) is not type or cls not in _FIELDS)
        and (not sql_only or not _postgres_field(field, path))
    ):
        return False
    data = field.__dict__
    if type(data) is not dict or not _FIELD_HOOKS.isdisjoint(data):
        return False
    if cls is models.JSONField and (field.encoder is not None or field.decoder is not None):
        return False
    if cls in _RELATIONS:
        rel = field.remote_field
        if (
            type(rel) is not cls.rel_class
            or type(rel.model) is not ModelBase
            or type(opts := vars(rel.model).get("_meta")) is not Options
            or type(field.to_fields) not in (list, tuple)
            or id(field) in path
        ):
            return False
        path = (*path, id(field))
        for name in field.to_fields:
            if not _field(_column(opts, name), path):
                return False
        if cls is models.ForeignObject:
            if type(field.from_fields) not in (list, tuple) or type(field.opts) is not Options:
                return False
            for name in field.from_fields:
                if not _field(_column(field.opts, name), path):
                    return False
    col = data.get("cached_col")
    if col is not None:
        if type(col) not in (expressions.Col, expressions.ColPairs):
            return False
        attrs = vars(col)
        if type(attrs) is not dict or not _COLUMN_HOOKS.isdisjoint(attrs):
            return False
    if cls is models.GeneratedField:
        # Django selects the column and uses its output field for conversion.
        # The database computes the value from the schema expression.
        output = data.get("output_field")
        if type(type(output)) is not type or type(output) not in _GENERATED_OUTPUTS or not _field(output):
            return False
        if col is not None and (
            type(col) is not expressions.Col
            or attrs.get("target") is not field
            or attrs.get("output_field") is not output
        ):
            return False
    return True


_ORDER_HOOKS = _core._OrmGuard(
    (
        *django_hooks(
            (expressions.F, expressions.OrderBy),
            (
                "__getattribute__",
                "resolve_expression",
                "get_source_expressions",
                "as_sql",
                "as_postgresql",
                "copy",
                "reverse_ordering",
                "asc",
                "desc",
            ),
        ).values(),
        constants(vars(expressions.F), ("name",)),
        constants(vars(expressions.OrderBy), ("expression", "descending", "nulls_first", "nulls_last")),
    )
)
_ORDER_KEYS = frozenset(("_constructor_args", "expression", "descending", "nulls_first", "nulls_last"))
_ORDER_SHAPES = (_ORDER_KEYS, _ORDER_KEYS | {"identity"})
_REFERENCE_KEYS = frozenset(("_constructor_args", "name"))


def _order_path(key):
    """Extract a related F() path only when the model can validate it below."""
    if type(key) is expressions.OrderBy:
        data = vars(key)
        if (
            type(data) is not dict
            or data.keys() not in _ORDER_SHAPES
            or type(data["descending"]) is not bool
            or type(data["nulls_first"]) not in (bool, NoneType)
            or type(data["nulls_last"]) not in (bool, NoneType)
        ):
            return None
        key = data["expression"]
    if type(key) is expressions.F:
        data = vars(key)
        if type(data) is dict and data.keys() == _REFERENCE_KEYS:
            name = data["name"]
            if type(name) is str and "__" in name:
                return name
    return None


_EXTRA_HOOKS = _core._OrmGuard(
    tuple(
        django_hooks(
            (expressions.RawSQL, expressions.Ref, PositionRef),
            ("__init__", "resolve_expression", "as_sql", "as_postgresql"),
        ).values()
    )
)


def _ordering(model, keys, pending, seen, aliases=(), query=None) -> bool:
    """Django expands related models' default ordering during compilation."""
    if type(keys) not in (list, tuple):
        return False
    if not keys or (id(model), id(keys), id(query)) in seen:
        return True
    seen.add((id(model), id(keys), id(query)))
    for key in keys:
        if type(key) is str:
            name = key.removeprefix("-")
            if query is not None and name in query.extra and "__" not in name:
                # Django can order by a hidden extra column through RawSQL.
                # The query walk still checks its bound parameters.
                value = query.extra[name]
                if (
                    type(value) is not tuple
                    or len(value) != 2
                    or type(value[0]) is not str
                    or type(value[1]) not in (list, tuple)
                    or not _EXTRA_HOOKS.unchanged()
                ):
                    return False
                continue
            if query is not None and keys is query.extra_order_by and "." in name:
                # Only extra(order_by=...) accepts a table-qualified column.
                table, _, column = name.partition(".")
                if (
                    model is None
                    or table != model._meta.db_table
                    or not column.isidentifier()
                    or "__" in column
                    or not _EXTRA_HOOKS.unchanged()
                ):
                    return False
                name = column
        elif type(key) in (expressions.OrderBy, expressions.F) and not _ORDER_HOOKS.unchanged():
            return False
        elif (name := _order_path(key)) is None:
            pending.append(key)
            continue
        elif name.partition("__")[0] in aliases:
            # Django can apply a custom transform to an annotation.
            return False
        if name in ("pk", "?") or name in aliases:
            continue
        target = model
        for part in name.split("__"):
            if target is None:
                return False
            opts = target._meta
            field = opts.pk if part == "pk" else _column(opts, part)
            if id(field) not in seen and not _field(field):
                return False
            target = field.remote_field.model if type(field) in _RELATIONS else None
        if target is not None and field.attname != part and not _ordering(target, target._meta.ordering, pending, seen):
            return False
    return True


def _registered(field, name):
    """Read Django's lookup registries. Do not call a field's lookup hooks."""
    instance = vars(field).get("instance_lookups", {})
    if type(instance) is not dict:
        return False
    lookup = instance.get(name)
    for base in type(field).__mro__:
        if base is RegisterLookupMixin:
            break
        attrs = vars(base)
        if base is not models.ForeignObject and not _LOOKUP_HOOKS.isdisjoint(attrs):
            return False
        if lookup is None and "class_lookups" in attrs:
            table = attrs["class_lookups"]
            if type(table) is not dict:
                return False
            lookup = table.get(name)
        # ForeignObject.get_class_lookups() excludes its base classes.
        if base is models.ForeignObject:
            break
    return lookup


def _lookup(model, key, seen, *, null=False) -> bool:
    """Inspect the registered lookup classes without constructing them."""
    if type(key) is not str:
        return False
    parts = key.split("__")
    for i, name in enumerate(parts):
        if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
            return False
        field = opts.pk if name == "pk" else _column(opts, name)
        if not _field(field):
            return False
        if i + 1 == len(parts):
            suffix = "exact"
            lookup = _registered(field, suffix)
            break
        if i + 2 == len(parts):
            suffix = parts[-1]
            lookup = _registered(field, suffix)
            if lookup is not None:
                break
        if type(field) not in _RELATIONS:
            return False
        model = field.remote_field.model
    candidates = (lookup,)
    if null and suffix in ("exact", "iexact"):
        candidates = (lookup, _registered(field, "isnull"))
    return all(type(cls) is type and cls in _LOOKUPS and _standard_sql(cls, seen) for cls in candidates)


def safe_filters(model, args: tuple, kwargs: dict) -> bool:
    """Check get() arguments before Django resolves them against the model."""
    if type(args) not in (tuple, list) or type(kwargs) is not dict or not standard_q():
        return False
    seen = set()
    for key, value in kwargs.items():
        if not safe_value(value) or not _lookup(model, key, seen, null=value is None):
            return False
    if not args:
        return True
    if not safe_value(args):
        return False
    pending = list(args)
    while pending:
        node = pending.pop()
        if type(node) is models.Q and id(node) not in seen:
            seen.add(id(node))
            pending.extend(node.children)
        elif type(node) is not tuple or len(node) != 2 or not _lookup(model, node[0], seen, null=node[1] is None):
            return False
    return True


_REVERSE_METHODS = frozenset(
    (
        "__getattribute__",
        "get_joining_fields",
        "get_reverse_joining_fields",
        "get_path_info",
        "get_reverse_path_info",
        "get_extra_restriction",
    )
)
_JOIN_METHODS = (*_REVERSE_METHODS, "path_infos", "reverse_path_infos")
_REVERSE_HOOKS = _core._OrmGuard(
    (
        *django_hooks((models.OneToOneField,), (*_JOIN_METHODS, "related_query_name", "unique")).values(),
        *django_hooks((OneToOneRel,), (*_JOIN_METHODS, "name")).values(),
        *django_hooks((ReverseOneToOneDescriptor,), ("__getattribute__", "__get__")).values(),
    )
)


def _reverse_model(model, name):
    """Recognize an ordinary reverse one-to-one path without evaluating the descriptor."""
    descriptor = vars(model).get(name)
    if type(descriptor) is not ReverseOneToOneDescriptor or not _REVERSE_HOOKS.unchanged():
        return None
    attrs = vars(descriptor)
    if type(attrs) is not dict or type(rel := attrs.get("related")) is not OneToOneRel:
        return None
    data = vars(rel)
    if (
        type(data) is not dict
        or not _REVERSE_METHODS.isdisjoint(data)
        or data.get("model") is not model
        or type(field := data.get("field")) is not models.OneToOneField
        or not _field(field)
        or field.remote_field is not rel
        or type(target := field.model) is not ModelBase
        or type(options := vars(target).get("_meta")) is not Options
    ):
        return None
    alias = data.get("related_query_name")
    if alias is None:
        alias = data.get("related_name")
    if alias is None:
        alias = options.model_name
    if type(alias) is str and alias == name and type(current := data.get("name", name)) is str and current == name:
        return target
    return None


def _model(model, related, seen, projected=False, *, sql_only=False) -> bool:
    """Check columns that Django can add during compilation, including implicit joins."""
    if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
        return False
    key = (id(model), id(related), projected)
    if key in seen:
        return True
    seen.add(key)
    if type(opts.parents) is not dict or type(related) not in (bool, dict):
        return False
    for parent in opts.parents:
        if not _model(parent, related is True, seen, sql_only=sql_only):
            return False
    attrs = vars(model)
    for field in opts.local_fields:
        cls = type(field)
        if not _field(field, sql_only=sql_only):
            # Resolved expressions carry their actual Col targets. The walk
            # below rejects any reference to this application field.
            if (
                projected
                and field is not opts.pk
                and type(cls) is type
                and cls not in _FIELDS
                and custom_scalar(field, cls, _FIELDS)
            ):
                continue
            return False
        descriptor = cls.forward_related_accessor_class if cls is models.ForeignObject else cls.descriptor_class
        if type(attrs.get(field.attname)) is not descriptor:
            return False
        seen.add(id(field))
        if (
            related is True
            and cls in _RELATIONS
            and not field.null
            and not _model(field.remote_field.model, True, seen, sql_only=sql_only)
        ):
            return False
    if type(related) is dict:
        for name, child in related.items():
            if type(name) is not str or type(child) is not dict:
                return False
            field = _column(opts, name)
            if field is None:
                target = _reverse_model(model, name)
            elif type(field) in _RELATIONS and id(field) in seen and field.name == name:
                target = field.remote_field.model
            else:
                return False
            if not _model(target, child, seen, sql_only=sql_only):
                return False
    return True


def _insert(query, pending) -> bool:
    model = query.model
    for base in model.__mro__[:-1]:
        attrs = vars(base)
        if (
            "__getattribute__" in attrs
            or "__setattr__" in attrs
            or ("__dict__" in attrs and type(attrs["__dict__"]) is not GetSetDescriptorType)
        ):
            return False
    if type(query.objs) not in (list, tuple) or type(query.fields) not in (list, tuple):
        return False
    for field in query.fields:
        # A file column is an ordinary path in SQL. FileField.pre_save()
        # can call storage.save() while compiling an INSERT.
        if type(field) in _FILE_FIELDS or not _field(field) or type(field).pre_save is not _PRE_SAVE[type(field)]:
            return False
    for obj in query.objs:
        if type(obj) is not model:
            return False
        data = vars(obj)
        if type(data) is not dict:
            return False
        for field in query.fields:
            if field.attname not in data:
                return False
            pending.append(data[field.attname])
    return True


def _query(query, pending, seen, sql_only) -> bool:
    cls = type(query)
    data = vars(query)
    if (
        type(data) is not dict
        or query.select_for_update is not False
        or not _standard_sql(cls, seen)
        or not _standard_sql(_COMPILERS[cls], seen)
        or not _standard_sql(expressions.Col, seen)
        or type(query.annotations) is not dict
        or type(query.extra_order_by) not in (tuple, list)
        or type(query.order_by) not in (tuple, list)
    ):
        return False
    ordering = query.extra_order_by or query.order_by
    if query.model is None:
        # Django uses a SELECT without a model for expression checks.
        if cls is not Query or query.select_related is not False:
            return False
    else:
        if type(query.model) is not ModelBase or type(opts := vars(query.model).get("_meta")) is not Options:
            return False
        if not ordering and query.default_ordering is not False:
            ordering = opts.ordering
        # Explicit SELECT columns are already resolved. String ordering and
        # DISTINCT paths receive their own field checks below.
        projected = (
            cls is Query
            and query.default_cols is False
            and query.select_related is False
            and query.combinator is None
            and type(query.alias_map) is dict
            and len(query.alias_map) == 1
            and type(ordering) in (tuple, list)
            and all(type(term) is str for term in ordering)
        )
        if not _model(query.model, query.select_related, seen, projected, sql_only=sql_only):
            return False
    if type(query.extra) is not dict or not _ordering(query.model, ordering, pending, seen, query.annotations, query):
        return False
    if not _ordering(query.model, query.distinct_fields, pending, seen, query.annotations):
        return False
    if cls is InsertQuery and not _insert(query, pending):
        return False
    if cls is UpdateQuery:
        if type(query.values) is not list or type(query.related_updates) is not dict or query.related_updates:
            return False
        for change in query.values:
            if (
                type(change) is not tuple
                or len(change) != 3
                or (change[1] is not None and change[1] is not query.model)
            ):
                return False
            pending.extend((change[0], change[2]))
    for key, item in data.items():
        # The ordering check traversed related F() paths with this model.
        # A generic expression walk cannot distinguish fields from transforms.
        if key in ("order_by", "extra_order_by") and item is ordering:
            continue
        if key not in ("model", "values", "objs"):
            pending.append(item)
    return True


def _driver_number(cls, database) -> bool:
    """Typed PostgreSQL parameters are scalars, including inside UNNEST arrays."""
    if cls.__base__ is not int and cls.__base__ is not float:
        return False
    numeric = database.types.numeric
    return (
        cls is numeric.Int4
        or cls is numeric.Int8
        or cls is numeric.Int2
        or cls is numeric.Float4
        or cls is numeric.Float8
    )


def safe_value(value: Any, *, database=None, sql_only=False) -> bool:
    """Walk arguments, including nested queries and expressions.

    With sql_only, the original Django thread retains result conversion.
    """
    if type(type(value)) is type and type(value) in _SCALARS:
        return True
    pending = [value]
    seen = set()
    while pending:
        value = pending.pop()
        cls = type(value)
        if type(cls) is not type and cls is not models.AutoField:
            if database is None and (cls is OnConflict or cls is expressions.WindowFrameExclusion):
                continue
            return False
        # Most containers on a new Query are empty. Skip them before
        # adding any entries to the cycle detector.
        if cls in _SCALARS or (cls in _CONTAINERS and not value):
            continue
        if database is not None and _driver_number(cls, database):
            continue
        key = id(value)
        if key in seen:
            continue
        seen.add(key)
        if cls in (list, tuple, set, frozenset, ExplainInfo):
            pending.extend(value)
        elif cls is dict:
            pending.extend(value)
            pending.extend(value.values())
        elif database is not None and cls is database.types.json.Jsonb:
            if value.dumps is not None and value.dumps is not json.dumps:
                return False
            pending.append(value.obj)
        elif database is not None and cls is database.Binary:
            pending.append(value.obj)
        elif cls in _FIELDS:
            if not _field(value):
                return False
        elif cls in _COMPILERS:
            if not _query(value, pending, seen, sql_only):
                return False
        elif (core_node := cls in _NODES) or (sql_only and _orm_contrib.node(value, pending)):
            if core_node and not _standard_sql(cls, seen):
                return False
            if cls in (expressions.OrderBy, expressions.F) and not _ORDER_HOOKS.unchanged():
                return False
            data = vars(value)
            if type(data) is not dict:
                return False
            if cls is ExtraWhere:
                sqls = data.get("sqls")
                if type(sqls) not in (list, tuple) or any(type(sql) is not str for sql in sqls):
                    return False
            # Django resolves F references in ORDER BY at compile time.
            # A path can contain an application transform.
            if cls in _REFERENCES:
                name = data.get("name")
                if type(name) is str and "__" in name:
                    return False
            for name, item in data.items():
                if name == "convert_value":
                    if not _django_converter(item):
                        return False
                elif name not in ("_constructor_args", "identity"):
                    pending.append(item)
        elif cls in (ManyToOneRel, OneToOneRel, ForeignObjectRel):
            if type(data := vars(value)) is not dict or "get_extra_restriction" in data:
                return False
            pending.append(value.field)
        elif cls in (dt.time, dt.datetime):
            if type(value.tzinfo) not in (NoneType, dt.timezone, ZoneInfo):
                return False
        elif sql_only:
            if not _field(value, sql_only=True):
                return False
        else:
            return False
    return True


def can_compile_query(query: Query, *, sql_only=False) -> bool:
    """Inspect a resolved query without invoking its methods."""
    return type(type(query)) is type and type(query) in _COMPILERS and safe_value(query, sql_only=sql_only)


def can_compile(compiler: Any) -> bool:
    """Django compilers only. A custom compiler can change execution semantics."""
    cls = type(compiler)
    if type(cls) is not type or cls not in _COMPILERS.values():
        return False
    data = vars(compiler)
    if type(data) is not dict or not _COMPILER_HOOKS.isdisjoint(data):
        return False
    query = compiler.query
    # Only the SQL moves to the loop here. Direct calls must also check row construction.
    return (
        can_compile_query(query, sql_only=cls in (pg.SQLCompiler, pg.SQLAggregateCompiler))
        and _COMPILERS[type(query)] is cls
        and safe_value(data.get("returning_fields"))
    )


def can_bind(params, database) -> bool:
    """psycopg can defer application code until it adapts a parameter."""
    if type(params) is dict:
        params = params.values()
    elif type(params) not in (tuple, list):
        return params is None
    for value in params:
        cls = type(value)
        if type(cls) is type:
            if cls in _SCALARS:
                continue
            if database is not None and _driver_number(cls, database):
                continue
        if not safe_value(value, database=database):
            return False
    return True
