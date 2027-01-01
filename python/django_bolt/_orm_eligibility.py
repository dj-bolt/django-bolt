"""Recognize statements Django can compile on an event loop.

Inspect stored values instead of calling expression methods. Even
get_source_expressions() can run user code. Do not cache a decision about
a mutable query, field, or model.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import enum
import sys
from decimal import Decimal
from enum import EnumType, IntEnum, IntFlag, StrEnum
from inspect import getattr_static
from types import FunctionType, GetSetDescriptorType, MethodType, NoneType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from django import VERSION
from django.core.files import base as file_base
from django.core.files.images import ImageFile
from django.db import models
from django.db.backends.postgresql import compiler as pg
from django.db.models import aggregates, expressions, fields, functions, lookups
from django.db.models.base import ModelBase
from django.db.models.constants import OnConflict
from django.db.models.enums import ChoicesType
from django.db.models.fields import composite, related_lookups, tuple_lookups
from django.db.models.fields.files import FieldFile, FileDescriptor, ImageFieldFile, ImageFileDescriptor
from django.db.models.fields.proxy import OrderWrt
from django.db.models.fields.related_descriptors import ReverseOneToOneDescriptor
from django.db.models.fields.reverse_related import ForeignObjectRel, ManyToManyRel, ManyToOneRel, OneToOneRel
from django.db.models.options import Options
from django.db.models.query_utils import DeferredAttribute, RegisterLookupMixin
from django.db.models.sql import compiler as sql_compiler
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import ExplainInfo, Query
from django.db.models.sql.subqueries import AggregateQuery, DeleteQuery, InsertQuery, UpdateQuery
from django.db.models.sql.where import ExtraWhere, NothingNode, WhereNode
from django.utils import deconstruct, safestring, tree
from django.utils.functional import cached_property
from django.utils.safestring import SafeData, SafeString

from . import (
    _core,
    _orm_bulk_expressions,
    _orm_contrib,
    _orm_functions,
    _orm_ip,
    _orm_json_encoder,
    _orm_nested,
    _orm_ranges,
    _orm_resolved_json,
    _orm_transforms,
)
from ._orm_generic import content_type_join, ordering_path, worker_filter
from ._orm_hooks import (
    CLASS_METADATA,
    _native,
    constants,
    custom_scalar,
    django_hooks,
    original,
    standard_q,
    through_accessors,
)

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
_FILE_FIELDS = {models.FileField: FileDescriptor, models.ImageField: ImageFileDescriptor}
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
_NODES.update(_orm_resolved_json.NODES)
_NODES.difference_update(_COMPILERS)


def _hooks(classes):
    return frozenset(
        name for cls in classes for base in cls.__mro__ for name, item in vars(base).items() if callable(item)
    )


_FIELD_HOOKS = _hooks(_FIELDS) | {"get_placeholder", "get_placeholder_sql", "get_lookups", "get_class_lookups"}
_COLUMN_HOOKS = _hooks((expressions.Col, expressions.ColPairs)) | {"as_postgresql"}
# Only classes whose _field() rule consists of the two instance checks.
# Relations, codecs, generated fields and custom classes stay in Python.
_SCALAR_FIELDS = _core._OrmScalarFields(
    (*(_GENERATED_OUTPUTS - {models.GenericIPAddressField, models.JSONField}), models.AutoField),
    _FIELD_HOOKS.isdisjoint,
    _COLUMN_HOOKS.isdisjoint,
)
_COMPILER_CLASSES = _COMPILERS.values()
_COMPILER_HOOKS = _hooks(_COMPILER_CLASSES)
_PRE_SAVE = {cls: cls.pre_save for cls in _FIELDS}
_PREPARE_DEFAULTS = VERSION < (6, 1)
_LOOKUP_HOOKS = frozenset({"get_lookup", "_get_lookup", "get_lookups", "get_class_lookups", "get_instance_lookups"})
_REFERENCES = {cls for cls in _NODES if issubclass(cls, models.F)}
_LOOKUPS = {cls for cls in _NODES if issubclass(cls, lookups.Lookup)}
_FUNCTIONS = {cls for cls in _NODES if issubclass(cls, expressions.Func)}
_RELATED_TUPLES = {
    related_lookups.RelatedIn,
    related_lookups.RelatedExact,
    related_lookups.RelatedGreaterThan,
    related_lookups.RelatedGreaterThanOrEqual,
    related_lookups.RelatedLessThan,
    related_lookups.RelatedLessThanOrEqual,
}


# Query metadata and path resolution are also used by the compiler fallback.
# Check before dispatch, so a replaced delegate stays on its calling thread.
_QUERY_METHODS = frozenset(
    (
        "__getattribute__",
        "__getattr__",
        "clone",
        "get_initial_alias",
        "table_alias",
        "ref_alias",
        "unref_alias",
        "reset_refcounts",
        "join",
        "is_nullable",
        "set_values",
        "add_annotation",
        "add_select_col",
        "get_compiler",
        "get_meta",
        "_get_col",
        "get_select_mask",
        "_get_defer_select_mask",
        "_get_only_select_mask",
        "resolve_ref",
        "names_to_path",
        "try_transform",
        "setup_joins",
        "trim_joins",
        "join_parent_model",
    )
)
# PostgreSQL compares the types of both columns when it prepares a JOIN.
# Reuse the column guards for late joins from ordering and select_related().
_COLUMN_TYPE_HOOKS = tuple(
    django_hooks(
        _FIELDS,
        ("column", "get_internal_type", "db_type", "db_type_parameters", "rel_db_type", "cast_db_type"),
    ).values()
)
_QUERY_GUARDS = {
    cls: _core._OrmGuard(
        (
            *django_hooks((cls,), _QUERY_METHODS).values(),
            *django_hooks((WhereNode,), ("clone", "split_having_qualify", "get_group_by_cols")).values(),
            # A late select_related or ordering path may create its first
            # join after the eligibility walk has checked alias_map.
            *django_hooks(
                (Join, BaseTable),
                (
                    "__new__",
                    "__init__",
                    "__getattribute__",
                    "__getattr__",
                    "__eq__",
                    "__hash__",
                    "relabeled_clone",
                    "promote",
                    "demote",
                    "as_sql",
                    "as_postgresql",
                ),
            ).values(),
            constants(Join, identity=original(Join, "identity", property)),
            constants(BaseTable, ("table_name", "table_alias"), identity=original(BaseTable, "identity", property)),
            # Even an implicit SELECT can read Field.column. Recheck each
            # built-in class once, independently of the projection width.
            *_COLUMN_TYPE_HOOKS,
            constants(
                Query,
                ("table_map", "alias_map", "alias_refcount"),
                base_table_class=BaseTable,
                join_class=Join,
                base_table=original(Query, "base_table", cached_property),
                annotation_select=original(Query, "annotation_select", property),
                extra_select=original(Query, "extra_select", property),
                annotation_select_mask=None,
                _annotation_select_cache=None,
                selected=None,
            ),
            constants(vars(sql_compiler), select_related_descend=_native(sql_compiler.select_related_descend)),
            constants(vars(composite), unnest=_native(composite.unnest)),
        )
    )
    for cls in _COMPILERS
}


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
    if type(factory) is cached_property and _native(factory.func) is not None:
        # Generated numeric converters use a code object from this factory.
        actual = value.__code__
        for candidate in factory.func.__code__.co_consts:
            if actual is candidate:
                return True
    return False


def owner_converters(compiler):
    """A worker-rendered projection can also own its result conversion.

    Inspect the selected objects without calling get_db_converters() early.
    Django invokes that hook only once it starts processing the result.
    """
    for expr, _sql, _alias in compiler.select or ():
        # Model columns have the normal row-construction policy. Only a
        # projection supplied by the worker can add converter ownership.
        if type(expr) is expressions.Col or type(expr) is expressions.ColPairs:
            continue
        field = getattr_static(expr, "output_field", None)
        if not _field(field) or _native(getattr_static(field, "get_db_converters", None)) is None:
            return True
        if _native(getattr_static(expr, "get_db_converters", None)) is None:
            return True
        converter = getattr_static(expr, "convert_value", None)
        if type(converter) is cached_property:
            if _native(converter.func) is None:
                return True
        elif not _django_converter(converter):
            return True
    return False


# A field used only to filter or order a result never invokes
# select_format(). Check these guards once per selected field class.
_FIELD_FORMATS = {cls: _core._OrmGuard(tuple(django_hooks((cls,), ("select_format",)).values())) for cls in _FIELDS}

# Preserve custom SQL and output type hooks. Each expression class has its
# own guard, so an override only excludes queries using that class.
_SQL_HOOKS = frozenset(
    (
        "__getattribute__",
        "__getattr__",
        "as_sql",
        "as_postgresql",
        "select_format",
        # Query.clone() asks each predicate for a clone when present.
        # A private compilation copy must never call application code here.
        "clone",
        "_resolve_output_field",
        # Django may traverse a lookup again while replacing window columns
        # with references to a derived table, even on an already resolved query.
        "get_source_expressions",
        "set_source_expressions",
        "rhs_is_direct_value",
        "replace_expressions",
        "resolve_expression",
    )
)


def _constructor(owner):
    # @deconstructible installs a static method that closes over the
    # decorated class. A constructor copied from another class is invalid.
    value = vars(owner).get("__new__")
    if (
        type(value) is staticmethod
        and type(method := value.__func__) is FunctionType
        and method.__globals__ is vars(deconstruct)
        and method.__code__.co_freevars == ("klass",)
        and method.__closure__
        and method.__closure__[0].cell_contents is owner
    ):
        return value
    return object()


_COLUMN_CONSTRUCTION = (
    constants(expressions.Col, ("__new__",)),
    constants(expressions.Expression, __new__=_constructor(expressions.Expression)),
)

# WhereNode may traverse the operands to split HAVING before the renderer
# reaches an individual lookup. Check class descriptors before that traversal.
_PREDICATE_FLAGS = frozenset(("contains_aggregate", "contains_over_clause"))
_LOOKUP_MEMBERS = _PREDICATE_FLAGS | {"lhs", "rhs", "bilateral_transforms"}
_WHERE_MEMBERS = _PREDICATE_FLAGS | {"_contains_aggregate", "_contains_over_clause"}
_COLUMN_MEMBERS = _PREDICATE_FLAGS | {
    "alias",
    "target",
    "output_field",
    "_constructor_args",
    "identity",
    "__hash__",
    "copy",
}
_NODE_MEMBERS = {
    WhereNode: _WHERE_MEMBERS,
    expressions.Col: _COLUMN_MEMBERS,
    **dict.fromkeys(_LOOKUPS, _LOOKUP_MEMBERS),
}
_SQL = {
    cls: _core._OrmGuard(
        (
            *django_hooks((cls,), _SQL_HOOKS.union(_NODE_MEMBERS.get(cls, ()))).values(),
            *(_COLUMN_CONSTRUCTION if cls is expressions.Col else ()),
            *((constants(cls, conditional=True),) if cls is WhereNode else ()),
            *_orm_functions.guards(cls),
        ),
        replacement=_orm_nested.REPLACEMENT if cls in _COMPILERS else None,
    )
    for cls in _NODES.union(_COMPILERS, _COMPILERS.values())
    if _orm_functions.standard_template(cls)
}

# The native walk returns nodes needing specialized rules intact. This
# includes generic joins and lookups with a composite key on the left.
_TREE_GUARD = _core._OrmTreeGuard(
    tuple(_SCALARS),
    [
        (cls, _SQL[cls], cls in _FUNCTIONS)
        for cls in (
            WhereNode,
            NothingNode,
            BaseTable,
            Join,
            expressions.Value,
            expressions.Col,
            expressions.ColPairs,
            expressions.Case,
            expressions.When,
            expressions.ExpressionWrapper,
            expressions.NegatedExpression,
            expressions.Ref,
            expressions.CombinedExpression,
            expressions.DurationExpression,
            expressions.TemporalSubtraction,
            expressions.Subquery,
            expressions.Exists,
            expressions.Star,
            expressions.DatabaseDefault,
            expressions.RawSQL,
            *_LOOKUPS,
            *(_FUNCTIONS - {expressions.Func}),
        )
        if cls in _SQL
    ],
    expressions.Col,
    _SQL_HOOKS,
    column_pairs=expressions.ColPairs,
    join=Join,
    join_fields=(*_RELATIONS, ManyToOneRel, OneToOneRel, ForeignObjectRel),
)


# Retain the actual class dictionaries. Code replacing one of Django's SQL
# hooks after initialization must still see the original operation.
_STANDARD_COMPILER = _core._OrmGuard(
    (
        *django_hooks(
            (pg.SQLCompiler,),
            (
                "as_sql",
                "compile",
                "pre_sql_setup",
                "setup_query",
                "get_default_columns",
                "get_select",
                "get_order_by",
                "_order_by_pairs",
                "find_ordering_name",
                "_setup_joins",
                "get_group_by",
                "get_from_clause",
                "get_distinct",
                "get_combinator_sql",
                "_get_combinator_part_sql",
                "get_qualify_sql",
                "get_related_selections",
                "get_select_for_update_of_arguments",
                "get_extra_select",
                "quote_name",
                "quote_name_unless_alias",
            ),
        ).values(),
        *django_hooks((expressions.F,), ("__init__", "resolve_expression")).values(),
        *django_hooks((expressions.Ref,), ("__init__", "resolve_expression", "as_sql", "as_postgresql")).values(),
        *django_hooks((lookups.Lookup, expressions.Ref), ("get_source_expressions", "replace_expressions")).values(),
        *django_hooks((WhereNode,), ("leaves", "replace_expressions", "split_having_qualify")).values(),
        constants(WhereNode, ("__init__",)),
        constants(tree.Node, __init__=original(tree.Node, "__init__")),
        *django_hooks(
            (functions.Random, functions.Cast), ("__init__", "resolve_expression", "as_sql", "as_postgresql")
        ).values(),
        *django_hooks((expressions.Col, expressions.ColPairs), ("relabeled_clone",)).values(),
        *django_hooks((expressions.Col,), ("as_sql", "as_postgresql")).values(),
        *django_hooks(
            (*_RELATIONS, ForeignObjectRel, ManyToOneRel, OneToOneRel), ("get_extra_restriction", "get_joining_fields")
        ).values(),
    )
)


_SUPPORTED = VERSION[:2] in ((5, 2), (6, 0), (6, 1))


def standard_compiler():
    """Check the Django methods shared by direct and resolved compilation."""
    return _SUPPORTED and _STANDARD_COMPILER.unchanged()


def _standard_sql(cls, seen) -> bool:
    if cls in seen:
        return True
    if (guard := _SQL.get(cls)) is None or not guard.unchanged():
        return False
    seen.add(cls)
    return True


# Late ordering, deferred selections and parent joins may consult these
# methods after validation. Never invoke a replacement on a borrowed wrapper.
_OPTIONS_METHODS = frozenset(
    (
        "__getattribute__",
        "__getattr__",
        "get_field",
        "get_fields",
        "_get_fields",
        "get_path_to_parent",
        "get_ancestor_link",
        "get_parent_list",
    )
)
_OPTIONS = _core._OrmGuard(
    (
        *django_hooks((Options,), _OPTIONS_METHODS).values(),
        constants(Options, _forward_fields_map=original(Options, "_forward_fields_map", cached_property)),
    )
)


def ordinary_options(opts):
    return (
        type(opts) is Options
        and _OPTIONS.unchanged()
        and type(data := vars(opts)) is dict
        and data.keys().isdisjoint(_OPTIONS_METHODS)
    )


_UNKNOWN_COLUMN = object()


def _column(opts, name):
    """Find a forward field without asking Django to resolve application fields."""
    result = _forward_column(opts, name, ())
    return None if result is _UNKNOWN_COLUMN else result


def _forward_column(opts, name, parents):
    if name is None:
        return opts.pk
    if type(name) is not str:
        return None
    if (columns := vars(opts).get("_forward_fields_map")) is not None:
        return columns.get(name) if type(columns) is dict else _UNKNOWN_COLUMN
    for field in opts.local_fields:
        cls = type(field)
        if cls is not models.AutoField and (type(cls) is not type or cls not in _FIELDS):
            return _UNKNOWN_COLUMN
        if name in (field.name, field.attname):
            return field
    # Django may not have built the field map yet. A diamond can reach
    # the same field twice. A shadowed or uninspectable path is ambiguous.
    if type(opts.parents) is not dict or id(opts) in parents:
        return _UNKNOWN_COLUMN
    found = None
    for parent in opts.parents:
        if type(parent) is not ModelBase or type(base := vars(parent).get("_meta")) is not Options:
            return _UNKNOWN_COLUMN
        field = _forward_column(base, name, (*parents, id(opts)))
        if field is not None:
            if field is _UNKNOWN_COLUMN or (found is not None and field is not found):
                return _UNKNOWN_COLUMN
            found = field
    return found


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
    "pre_save",
    "has_db_default",
    "to_python",
    "select_format",
    "from_db_value",
)
_ARRAY_FIELD_HOOKS = (*_PG_FIELD_HOOKS, "base_field", "size", "db_collation", "_from_db_value")
_TYPE_PARAMETERS = ("max_length", "max_digits", "decimal_places")
_ARRAY_BASES = {
    cls: _core._OrmGuard(
        tuple(django_hooks((cls,), (*_PG_FIELD_HOOKS, "rel_db_type", "db_collation", *_TYPE_PARAMETERS)).values())
    )
    for cls in (*_GENERATED_OUTPUTS, models.AutoField)
}
_ARRAY_RELATIONS = {
    cls: _core._OrmGuard(tuple(django_hooks((cls,), (*_PG_FIELD_HOOKS, "target_field")).values()))
    for cls in (models.ForeignKey, models.OneToOneField)
}


def _postgres_field(field, path, *, metadata):
    """Only compile resolved columns. Django's original thread still converts their results."""
    cls = type(field)
    if not _orm_contrib.standard(cls, "fields.array", ("ArrayField",), _ARRAY_FIELD_HOOKS):
        if _orm_contrib.standard(cls, "fields.ranges", _orm_ranges.BASES, (*_PG_FIELD_HOOKS, "default_bounds")):
            if not _orm_ranges.field(field):
                return False
            base = vars(field)["base_field"]
            return _ARRAY_BASES[type(base)].unchanged() and _field(base)
        return _orm_contrib.standard(cls, "fields.hstore", ("HStoreField",), _PG_FIELD_HOOKS) or _orm_contrib.standard(
            cls, "search", ("SearchVectorField", "SearchQueryField", "_Float4Field"), _PG_FIELD_HOOKS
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
    cls = type(base)
    if cls is models.ForeignKey or cls is models.OneToOneField:
        # ArraySubquery takes its field from the selected column's target.
        # A trimmed relation binds through its remote scalar field. Verify
        # the cached target without evaluating the target_field property.
        if not _ARRAY_RELATIONS[cls].unchanged() or not _field(base) or len(base.to_fields) != 1:
            return False
        targets = vars(base).get("foreign_related_fields")
        if (
            type(targets) is not tuple
            or len(targets) != 1
            or targets[0] is not _column(base.remote_field.model._meta, base.to_fields[0])
        ):
            return False
        base = targets[0]
        cls = type(base)
    # Django's AutoField has its own metaclass. An array of primary keys
    # needs the same exact-type exception as an ordinary projected key.
    if cls is not models.AutoField and type(cls) is not type:
        return False
    if cls not in _FIELDS:
        # The implicit projection and a plain NULL array do not call
        # element converters. A typed placeholder still needs db_type().
        stock = _scalar_base(cls) if metadata else None
        if stock is None:
            return _field(base, (*path, id(field)), sql_only=True, metadata=metadata)
        if stock is models.JSONField or stock in _FILE_FIELDS:
            return False
        data = object.__getattribute__(base, "__dict__")
        if type(data) is not dict or not _FIELD_HOOKS.isdisjoint(data):
            return False
    else:
        stock = cls
    guard = _ARRAY_BASES.get(stock)
    if guard is None or not guard.unchanged() or (stock is cls and not _field(base)):
        return False
    # Django interpolates these values into the PostgreSQL cast.
    data = vars(base)
    return all(type(data.get(name)) in (NoneType, int) for name in _TYPE_PARAMETERS)


def _field(field, path=(), *, sql_only=False, metadata=False, metadata_target=False) -> bool:
    cls = type(field)
    if (
        cls is not models.AutoField
        and (type(cls) is not type or cls not in _FIELDS)
        and (not sql_only or not _postgres_field(field, path, metadata=metadata))
    ):
        return False
    data = field.__dict__
    if type(data) is not dict:
        return False
    if not _FIELD_HOOKS.isdisjoint(data):
        # ArrayField installs its bound converter on the instance when
        # elements require conversion, e.g. an array of JSONField values.
        converter = data.get("from_db_value")
        if (
            not sql_only
            or type(converter) is not MethodType
            or converter.__self__ is not field
            or converter.__func__ is not vars(cls).get("_from_db_value")
            or _FIELD_HOOKS.intersection(data) != {"from_db_value"}
            or not _orm_contrib.standard(cls, "fields.array", ("ArrayField",), _ARRAY_FIELD_HOOKS)
        ):
            return False
    if cls is models.GenericIPAddressField and not _orm_ip.ordinary(_LITERAL_HOOKS):
        return False
    if cls is models.JSONField:
        if not _orm_resolved_json.ordinary_field():
            return False
        if not metadata and (
            data.get("decoder") is not None
            or ((encoder := data.get("encoder")) is not None and not _orm_json_encoder.ordinary_encoder(encoder))
        ):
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
            if _field(_column(opts, name), path):
                continue
            # A worker can use the target column while retaining all
            # preparation of the foreign key value on its own thread.
            pk = opts.pk
            if not (
                metadata_target
                and type(type(pk)) is type
                and _implicit_scalar(pk, type(pk), rel.model, vars(rel.model), primary=True)
                and (name is None or type(name) is str and name == pk.name)
            ):
                return False
        if cls is models.ForeignObject:
            if type(field.from_fields) not in (list, tuple) or type(field.opts) is not Options:
                return False
            for name in field.from_fields:
                if not _field(_column(field.opts, name), path):
                    return False
    col = data.get("cached_col")
    if col is not None:
        if type(col) is not expressions.Col and type(col) is not expressions.ColPairs:
            return False
        attrs = vars(col)
        if type(attrs) is not dict or not _COLUMN_HOOKS.isdisjoint(attrs):
            return False
    if cls is models.GeneratedField:
        # Django selects the column and uses its output field for conversion.
        # The database computes the value from the schema expression.
        output = data.get("output_field")
        if (
            type(type(output)) is not type
            or (type(output) not in _GENERATED_OUTPUTS and (not sql_only or type(output) in _FIELDS))
            or not _field(output, sql_only=sql_only)
        ):
            return False
        if col is not None and (
            type(col) is not expressions.Col
            or attrs.get("target") is not field
            or attrs.get("output_field") is not output
        ):
            return False
    return True


_ORDER_BY = (
    constants(vars(sql_compiler), PositionRef=PositionRef),
    constants(
        expressions.OrderBy,
        ("expression", "descending", "nulls_first", "nulls_last"),
        __new__=_constructor(expressions.OrderBy),
        template=vars(expressions.OrderBy).get("template")
        if _orm_functions.standard_template(expressions.OrderBy)
        else object(),
    ),
    *(constants(owner, ("refs", "source", "ordinal", "__new__")) for owner in (PositionRef, expressions.Ref)),
)
_ORDER_HOOKS = _core._OrmGuard(
    (
        *django_hooks(
            (expressions.F, expressions.OrderBy, PositionRef),
            (
                "__init__",
                "__setattr__",
                "__getattribute__",
                "resolve_expression",
                "get_source_expressions",
                "set_source_expressions",
                "as_sql",
                "as_postgresql",
                "copy",
                "reverse_ordering",
                "asc",
                "desc",
            ),
        ).values(),
        constants(vars(expressions.F), ("name",)),
        *_ORDER_BY,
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
    (
        constants(Query, extra_tables=()),
        *django_hooks(
            (expressions.RawSQL, expressions.Ref, PositionRef),
            ("__init__", "resolve_expression", "as_sql", "as_postgresql"),
        ).values(),
    )
)


# Keys with nested F references resolve their paths against the ordering
# model. Restrict the traversal to Django's known expression inputs. Other
# attributes, including parameters and annotations, stay in the normal walk.
_ORDER_INPUTS = {
    expressions.Col: (),
    expressions.Value: (),
    expressions.Case: ("cases", "default"),
    expressions.When: ("condition", "result"),
    expressions.OrderBy: ("expression",),
    expressions.ExpressionWrapper: ("expression",),
    expressions.Window: ("source_expression", "partition_by", "order_by", "frame"),
    expressions.Subquery: ("query",),
    expressions.Exists: ("query",),
    WhereNode: ("children",),
}
_ORDER_INPUTS.update(
    {
        cls: ("source_expressions", "filter", "order_by")
        if issubclass(cls, aggregates.Aggregate)
        else ("source_expressions",)
        for cls in _NODES
        if issubclass(cls, expressions.Func)
    }
)
_ORDER_INPUTS.update(
    dict.fromkeys(
        (cls for cls in _NODES if issubclass(cls, (expressions.CombinedExpression, lookups.Lookup))), ("lhs", "rhs")
    )
)
_ORDER_METHODS = (
    "__getattribute__",
    "__getattr__",
    "__setattr__",
    "__getstate__",
    "__setstate__",
    "__copy__",
    "copy",
    "relabeled_clone",
    "get_source_fields",
    "prefix_references",
    "reverse_ordering",
    "asc",
    "desc",
)
_ORDER_LOOKUP_METHODS = ("__init__", "get_prep_lhs", "get_prep_lookup", "get_db_prep_lookup")
_ORDER_CONDITIONS = _core._OrmGuard(
    (
        *django_hooks((models.Q,), ("__getattribute__", "__getattr__", "children", "connector", "negated")).values(),
        *django_hooks(
            (expressions.Col,), ("__init__", "get_lookup", "get_transform", "copy", "relabeled_clone")
        ).values(),
        *django_hooks(
            (Query,), ("_add_q", "build_filter", "build_lookup", "resolve_lookup_value", "solve_lookup_type")
        ).values(),
    )
)
_ORDER_INPUT_GUARDS = {
    cls: _core._OrmGuard(
        tuple(
            django_hooks(
                (cls,),
                ("__getattribute__", "clone", "children")
                if cls is WhereNode
                else (*_ORDER_METHODS, *names, *(_ORDER_LOOKUP_METHODS if cls in _LOOKUPS else ())),
            ).values()
        )
    )
    for cls, names in _ORDER_INPUTS.items()
}
_OUTER_REF = _core._OrmGuard(
    (
        *django_hooks((expressions.ResolvedOuterRef,), ("__getattribute__", "resolve_expression")).values(),
        constants(expressions.ResolvedOuterRef, ("name",)),
    )
)


def _order_subquery(query, stack):
    # Query.resolve_expression() relabels these nodes when it changes the
    # alias prefix. Only immediate subquery references use the outer model.
    if type(query) is not Query or not _QUERY_GUARDS[Query].unchanged():
        return False
    data = vars(query)
    if (
        type(data) is not dict
        or type(where := data.get("where")) is not WhereNode
        or type(select := data.get("select", ())) is not tuple
        or type(annotations := data.get("annotations")) is not dict
    ):
        return False
    stack.append((where, True))
    stack.extend((term, True) for term in select)
    stack.extend((term, True) for term in annotations.values())
    return True


def _order_references(key, model, aliases=(), deferred=None, *, all_fields=False):
    """Collect related paths and stored queries without resolving them."""
    refs = {}
    stack = [(key, False)]
    visited = set()
    while stack:
        value, inner = stack.pop()
        cls = type(value)
        if type(cls) is not type:
            continue
        if cls is expressions.F or cls is expressions.ResolvedOuterRef:
            if (cls is expressions.ResolvedOuterRef) != inner:
                return None
            if not _ORDER_HOOKS.unchanged() or (inner and not _OUTER_REF.unchanged()):
                return None
            data = vars(value)
            if type(data) is not dict or data.keys() != _REFERENCE_KEYS or type(name := data["name"]) is not str:
                return None
            if "__" in name or all_fields:
                if name.startswith("-"):
                    return None
                refs[id(value)] = name
            continue
        if cls in _SCALARS or (id(value), inner) in visited:
            continue
        visited.add((id(value), inner))
        if cls is models.Q:
            # An unresolved CASE condition can contain both keyword filters
            # and boolean expressions. Inspect each lookup here and traverse
            # its RHS in the same scope as the other operands.
            if inner or not standard_q() or not _ORDER_CONDITIONS.unchanged():
                return None
            data = vars(value)
            if type(data) is not dict or type(children := data.get("children")) is not list:
                return None
            for child in children:
                if type(child) is tuple:
                    if len(child) != 2 or not _order_lookup(model, aliases, child, stack, visited, deferred):
                        return None
                    child = child[1]
                    if type(child) is models.QuerySet:
                        from ._orm_subqueries import scalar_operand  # noqa: PLC0415

                        query = scalar_operand(child)
                        if query is None or (type(query) is Query and not _order_subquery(query, stack)):
                            return None
                        refs[id(child)] = query
                        continue
                elif type(type(child)) is not type or type(child) not in _NODES:
                    return None
                stack.append((child, False))
            continue
        if cls in _ORDER_INPUTS:
            if not _ORDER_INPUT_GUARDS[cls].unchanged():
                return None
            inputs = _ORDER_INPUTS[cls]
        elif not (inputs := _orm_contrib.ordering_inputs(value)):
            continue
        data = vars(value)
        if (
            type(data) is not dict
            or any(type(name) is not str for name in data)
            or not data.keys().isdisjoint(_ORDER_METHODS)
        ):
            return None
        for name in inputs:
            item = data.get(name)
            if name == "query":
                if not inner and not _order_subquery(item, stack):
                    return None
            elif type(item) in (tuple, list):
                stack.extend((child, inner) for child in item)
            else:
                stack.append((item, inner))
    return refs


def _ordering(
    model, keys, pending, seen, aliases=(), query=None, filtered=None, *, sql_only=False, deferred=None
) -> bool:
    """Django expands related models' default ordering during compilation."""
    if type(keys) not in (list, tuple):
        return False
    if not keys or (marker := (id(model), id(keys), id(query))) in seen:
        return True
    # Even a plain string or Meta.ordering becomes an OrderBy during
    # compilation. A replacement can change the generated SQL.
    if _ORDER_HOOKS not in seen:
        if not _ORDER_HOOKS.unchanged():
            return False
        seen.add(_ORDER_HOOKS)
    seen.add(marker)
    for key in keys:
        if type(key) is str:
            name = key.removeprefix("-")
            if (
                "__" in name
                and query is not None
                and type(query.combinator) is str
                and name.partition("__")[0] in aliases
            ):
                # Combined queries reject transforms on an annotation
                # before resolving the transform or consulting its hooks.
                continue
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
                if model is None or not column.isidentifier() or "__" in column or not _EXTRA_HOOKS.unchanged():
                    return False
                if table != model._meta.db_table:
                    # Extra tables have no model metadata. Django uses the
                    # column as SQL, without looking up a field or transform.
                    tables = vars(query).get("extra_tables")
                    if (
                        not table.isidentifier()
                        or type(tables) is not tuple
                        or any(type(item) is not str for item in tables)
                        or table not in tables
                    ):
                        return False
                    continue
                name = column
        elif (name := _order_path(key)) is None:
            refs = _order_references(key, model, aliases, deferred)
            if refs is None:
                return False
            if not refs:
                pending.append(key)
            else:
                paths = tuple(path for path in refs.values() if type(path) is str)
                if not _ordering(
                    model, paths, pending, set(), aliases, filtered=filtered, sql_only=sql_only
                ) or not safe_value(key, sql_only=sql_only, _order_refs=refs):
                    return False
            continue
        if name in ("pk", "?"):
            continue
        if name in aliases:
            # Ordering by an alias that is absent from SELECT triggers a
            # second resolution of its expression, including nested copies.
            if type(aliases) is dict and query is not None and type(key) is str:
                mask = query.annotation_select_mask
                if mask is not None and (
                    type(mask) is not set or (name not in mask and _order_references(aliases[name], model) is None)
                ):
                    return False
            continue
        target = model
        parts = name.split("__")
        if type(aliases) is dict and parts[0] in aliases:
            annotation = aliases[parts[0]]
            if _order_references(annotation, model) is None:
                return False
            output = _orm_resolved_json.annotation_field(annotation) if sql_only else None
            if output is None:
                output = _orm_transforms.annotation_field(annotation, parts[1], postgres=sql_only)
            if sql_only and type(output) is models.JSONField:
                if not _field(output) or not _orm_resolved_json.ordering(output, parts[1:]):
                    return False
            elif output is None:
                if not sql_only or not _orm_contrib.annotation_ordering(annotation, parts[1:]):
                    return False
            elif sql_only and type(type(output)) is type and type(output) not in _FIELDS:
                if not _field(output, sql_only=True) or not _orm_contrib.ordering(output, parts[1:]):
                    return False
            elif not _orm_transforms.ordering(output, parts[1:]):
                return False
            continue
        field = None
        for index, part in enumerate(parts):
            if target is None:
                return False
            if index == 0 and filtered and part in filtered:
                target = filtered[part]
                field = None
                continue
            opts = target._meta
            previous = field
            field = opts.pk if part == "pk" else _column(opts, part)
            if field is None or type(field) is models.ManyToManyField:
                if (target := _reverse_related_model(target, part)) is None:
                    if sql_only and field is None and (target := _generic_target(opts, part, field)) is not None:
                        continue
                    # Django can trim a foreign key join and apply a transform
                    # to its target field, as in a date-valued primary key.
                    if (
                        field is not None
                        or type(previous) not in (models.ForeignKey, models.OneToOneField)
                        or len(previous.to_fields) != 1
                        or type(related := vars(opts).get("fields_map")) is not dict
                        or part in related
                        or not _orm_transforms.ordering(
                            _column(opts, previous.to_fields[0]), parts[index:], relation=previous, missing=sql_only
                        )
                    ):
                        return False
                    break
                field = None
                continue
            if id(field) not in seen and not _field(field, sql_only=sql_only):
                if sql_only and (target := _generic_target(opts, part, field)) is not None:
                    field = None
                    continue
                return False
            if sql_only and type(field) not in _FIELDS and index + 1 < len(parts):
                if not _orm_contrib.ordering(field, parts[index + 1 :]):
                    return False
                target = None
                break
            if type(field) is models.JSONField and index + 1 < len(parts):
                if not _orm_resolved_json.ordering(field, parts[index + 1 :]):
                    return False
                target = None
                break
            target = field.remote_field.model if type(field) in _RELATIONS else None
            if target is None and index + 1 < len(parts):
                if not _orm_transforms.ordering(field, parts[index + 1 :]):
                    return False
                break
        if (
            target is not None
            and (field is None or field.attname != part)
            and not _ordering(target, target._meta.ordering, pending, seen, sql_only=sql_only)
        ):
            return False
    return True


def _combined_paths(query, ordering, pending, sql_only):
    """Check transformations propagated into other SELECTs of a compound query."""
    paths = []
    for key in ordering:
        if type(key) is str:
            name = key.removeprefix("-")
            if name not in query.annotations and name.partition("__")[0] in query.annotations:
                # Django rejects an annotation transform before resolving it.
                continue
        else:
            name = _order_path(key)
            # A hidden sort expression is resolved separately against each
            # operand's annotations and field lookup registrations.
            if name is None:
                paths.append(key)
        if name and "__" in name:
            paths.append(key)
    selected = query.selected
    if selected is not None and type(selected) is not dict:
        return False
    columns = tuple(name for name in selected or () if type(name) is str and "__" in name)
    if not paths and not columns:
        return True
    # Django can add a hidden sort column to the immediate operands, and
    # propagate values() through nested operands without a selection. Each
    # can have different field-level transform registrations and aliases.
    stack = [query]
    checked = set()
    while stack:
        parent = stack.pop()
        if id(parent) in checked:
            continue
        checked.add(id(parent))
        if type(parent.combined_queries) is not tuple:
            return False
        for part in parent.combined_queries:
            if (
                type(part) is not Query
                or type(part.model) is not ModelBase
                or type(vars(part.model).get("_meta")) is not Options
                or type(part.annotations) is not dict
            ):
                return False
            if (
                parent is query
                and paths
                and not _ordering(part.model, paths, pending, set(), part.annotations, sql_only=sql_only)
            ):
                return False
            if columns and part.selected is None:
                if not _ordering(part.model, columns, pending, set(), part.annotations, sql_only=sql_only):
                    return False
                if part.combinator is not None:
                    stack.append(part)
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


def _order_lookup(model, aliases, child, stack, seen, deferred):
    """A CASE condition can refer to a selected or hidden annotation."""
    key, rhs = child
    if type(key) is not str:
        return False
    if aliases:
        # Match refs_expression()'s first prefix, including default
        # aggregate aliases such as posts__count. Never test an expression
        # for truth while determining whether the lookup is safe.
        parts = key.split("__")
        for index in range(1, len(parts) + 1):
            prefix = "__".join(parts[:index])
            if prefix in aliases:
                expr = aliases[prefix]
                stack.append((expr, False))
                return _alias_lookup(expr, parts[index:] or ("exact",), rhs is None, seen, deferred)
    return _lookup(model, key, seen, null=rhs is None, ordering=True)


def _alias_lookup(expr, path, null, seen, deferred, *, resolved_column=False):
    from . import _orm_schema  # noqa: PLC0415

    trimmed = resolved_column and type(expr) is expressions.Col
    field = _orm_transforms.annotation_field(expr, None, allow_trimmed_column=trimmed)
    if field is _orm_transforms.DEFERRED and deferred is not None:
        deferred[id(expr)] = expr
        return True
    cls = type(field)
    if type(cls) is not type and cls is not models.AutoField:
        return False
    guard = _orm_schema._FILTER_CHECKS.get(cls)
    if guard is None or not guard.unchanged() or not _field(field):
        return False
    name = path[0]
    if issubclass(type(expr), models.Transform):
        own = _orm_transforms.class_lookup(type(expr), name)
        if own is not None:
            if len(path) != 1 or not _order_lookup_class(own, seen):
                return False
            if not null or name not in ("exact", "iexact"):
                return True
            name = "isnull"
        if null and _orm_transforms.class_lookup(type(expr), "isnull") is not None:
            return False
    if len(path) > 1:
        lookup = _orm_transforms.transformed_lookup(field, path[:-1], path[-1])
        return not null and _order_lookup_class(lookup, seen)
    return _checked_lookup(field, name, _registered(field, name), seen, null=null, ordering=True)


def _lookup(model, key, seen, *, null=False, ordering=False) -> bool:
    """Inspect the registered lookup classes without constructing them."""
    if type(key) is not str:
        return False
    parts = key.split("__")
    for i, name in enumerate(parts):
        if type(model) is not ModelBase or type(opts := vars(model).get("_meta")) is not Options:
            return False
        field = opts.pk if name == "pk" else _column(opts, name)
        if ordering and i + 1 < len(parts) and (field is None or type(field) is models.ManyToManyField):
            if (model := _reverse_related_model(model, name)) is None:
                return False
            continue
        if not _field(field):
            return False
        if i + 1 == len(parts):
            suffix = "exact"
            lookup = _registered(field, suffix)
            break
        if i + 2 == len(parts):
            suffix = parts[-1]
            lookup = _registered(field, suffix)
            if lookup is not None or (ordering and type(field) is models.JSONField):
                break
        if type(field) not in _RELATIONS:
            if ordering and not null and i + 2 < len(parts):
                lookup = _orm_transforms.transformed_lookup(field, parts[i + 1 : -1], parts[-1])
                return _order_lookup_class(lookup, seen)
            return False
        model = field.remote_field.model
    return _checked_lookup(field, suffix, lookup, seen, null=null, ordering=ordering)


def _order_lookup_class(lookup, seen):
    return (
        type(lookup) is type
        and lookup in _LOOKUPS
        and _standard_sql(lookup, seen)
        and _ORDER_INPUT_GUARDS[lookup].unchanged()
    )


def _checked_lookup(field, suffix, lookup, seen, *, null, ordering):
    if (
        ordering
        and not null
        and (
            (type(field) is models.JSONField and lookup is None)
            or (type(lookup) is type and issubclass(lookup, models.Transform))
        )
    ):
        return _order_lookup_class(_orm_transforms.transformed_lookup(field, (suffix,)), seen)
    candidates = (lookup,)
    if null and suffix in ("exact", "iexact"):
        candidates = (lookup, _registered(field, "isnull"))
    if not all(type(cls) is type and cls in _LOOKUPS and _standard_sql(cls, seen) for cls in candidates):
        return False
    if not ordering:
        return True
    # Unlike an already resolved WHERE, a CASE in ORDER BY constructs the
    # lookup and prepares its RHS during compilation. Check cached registrations
    # too, since a cache and an instance registry can temporarily differ.
    from . import _orm_schema  # noqa: PLC0415

    guard = _orm_schema._FILTER_CHECKS.get(type(field))
    return (
        guard is not None
        and guard.unchanged()
        and all(
            _ORDER_INPUT_GUARDS[cls].unchanged() and _orm_schema._registered(field, name) is cls
            for name, cls in zip((suffix, "isnull"), candidates, strict=False)
        )
    )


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
_MANY_METHODS = frozenset(("_get_path_info", "_get_m2m_attr", "_get_m2m_reverse_attr"))
_MANY_HOOKS = _core._OrmGuard(
    (
        *django_hooks((models.ManyToManyField,), (*_JOIN_METHODS, *_MANY_METHODS, "related_query_name")).values(),
        *django_hooks((ManyToManyRel,), (*_JOIN_METHODS, "name")).values(),
    )
)


def _many_target(relation):
    """Check both through-table foreign keys selected while Django resolved the name."""
    if not _MANY_HOOKS.unchanged():
        return None
    reverse = type(relation) is ManyToManyRel
    field = vars(relation).get("field") if reverse else relation
    if (
        type(field) is not models.ManyToManyField
        or type(attrs := vars(field)) is not dict
        or not _MANY_METHODS.isdisjoint(attrs)
        or not _REVERSE_METHODS.isdisjoint(attrs)
        or type(remote := attrs.get("remote_field")) is not ManyToManyRel
        or (reverse and relation is not remote)
        or type(data := vars(remote)) is not dict
        or not _REVERSE_METHODS.isdisjoint(data)
        or data.get("field") is not field
        or type(through := data.get("through")) is not ModelBase
        or type(opts := vars(through).get("_meta")) is not Options
        or through_accessors(field, remote) is None
    ):
        return None
    source, target = attrs.get("model"), data.get("model")
    for cache, owner in (("_m2m_name_cache", source), ("_m2m_reverse_name_cache", target)):
        if (
            type(owner) is not ModelBase
            or type(name := attrs.get(cache)) is not str
            or type(link := _column(opts, name)) is not models.ForeignKey
            or not _field(link)
            or link.remote_field.model is not owner
        ):
            return None
    return source if reverse else target


def _reverse_related_model(model, name):
    """Use Django's resolved query names without building its relation graph or binding descriptors."""
    if (
        type(model) is not ModelBase
        or type(opts := vars(model).get("_meta")) is not Options
        or type(name) is not str
        or not _REVERSE_HOOKS.unchanged()
    ):
        return None
    forward = vars(opts).get("_forward_fields_map")
    if type(forward) is not dict:
        return None
    relation = forward.get(name)
    if relation is None:
        fields = vars(opts).get("fields_map")
        if type(fields) is not dict:
            return None
        relation = fields.get(name)
    if type(type(relation)) is not type or type(relation) not in (
        ManyToOneRel,
        OneToOneRel,
        ForeignObjectRel,
        ManyToManyRel,
        models.ManyToManyField,
    ):
        return None
    data = vars(relation)
    if (
        type(data) is not dict
        or not _REVERSE_METHODS.isdisjoint(data)
        or data.get("model") is not model
        or type(data.get("name")) is not str
        or data["name"] != name
    ):
        return None
    if type(relation) is ManyToManyRel or type(relation) is models.ManyToManyField:
        return _many_target(relation)
    if (
        type(type(field := data.get("field"))) is not type
        or type(field) not in _RELATIONS
        or not _field(field)
        or field.remote_field is not relation
        or type(target := field.model) is not ModelBase
        or type(options := vars(target).get("_meta")) is not Options
        or not _field(options.pk)
    ):
        return None
    return target


def _reverse_model(model, name):
    """Recognize an ordinary reverse one-to-one path without evaluating the descriptor."""
    # A child may inherit a reverse relation from a single concrete parent.
    # Walk only direct bases, without resolving descriptors or following mixins.
    while name not in vars(model):
        parents = vars(model)["_meta"].parents
        if type(parents) is not dict or len(parents) != 1:
            return None
        parent = next(iter(parents))
        if (
            model.__mro__[1] is not parent
            or type(parent) is not ModelBase
            or type(vars(parent).get("_meta")) is not Options
        ):
            return None
        model = parent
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


# A projection can use ordinary column metadata without preparing a value.
# Keep conversion hooks in the row builder. Every use for a lookup, explicit
# expression or write value requires separate validation.
_CONVERSION_METHODS = frozenset(
    (
        "pre_save",
        "save_form_data",
        "to_python",
        "get_prep_value",
        "get_db_prep_value",
        "get_db_prep_save",
        "from_db_value",
        "get_db_converters",
        "get_placeholder",
        "get_placeholder_sql",
    )
)
_SCALAR_LAYOUT = _core._OrmGuard(
    tuple(
        django_hooks(
            (*_GENERATED_OUTPUTS, *_FILE_FIELDS),
            (
                "__getattribute__",
                "__getattr__",
                "__eq__",
                "__hash__",
                "get_col",
                "cached_col",
                "select_format",
                "name",
                "attname",
                "column",
                "model",
                "concrete",
                "is_relation",
                "remote_field",
            ),
        ).values()
    )
)


def _scalar_base(cls, *, column=False, projection=False):
    """Inspect the actual class dictionaries before reading column metadata."""
    if not _SCALAR_LAYOUT.unchanged():
        return None
    for base in cls.__mro__:
        if base in _GENERATED_OUTPUTS or base in _FILE_FIELDS:
            return None if base is models.Field else base
        for name, value in vars(base).items():
            if name in CLASS_METADATA or (name == "class_lookups" and type(value) is dict):
                continue
            # An existing column needs no construction, migration or
            # serialization hooks. Keep array element casts stricter.
            if column and name in ("__init__", "deconstruct", "value_to_string") and type(value) is FunctionType:
                continue
            # A SELECT column doesn't resolve lookups. Check each actual
            # lookup, late ordering, and write independently. Only the
            # owning worker renders a custom predicate.
            if projection and name in ("get_lookup", "get_transform") and type(value) is FunctionType:
                continue
            if column and name == "db_returning" and type(value) is bool:
                continue
            # A FileField subclass may wrap the stored path in its own
            # FieldFile. Only a descriptor access instantiates the wrapper.
            # Projecting this column leaves that work on Django's thread.
            if (
                column
                and name == "attr_class"
                and issubclass(cls, models.FileField)
                and type(value) is type
                and issubclass(value, FieldFile)
            ):
                continue
            if name not in _CONVERSION_METHODS or type(value) is not FunctionType:
                return None
    return None


def _implicit_scalar(field, cls, model, attrs, *, primary=False, projection=False):
    if (base := _scalar_base(cls, column=True, projection=projection)) is None:
        return False
    expected = _FILE_FIELDS.get(base, DeferredAttribute)
    data = object.__getattribute__(field, "__dict__")
    if (
        type(data) is not dict
        or not _FIELD_HOOKS.isdisjoint(data)
        or data.get("model") is not model
        or data.get("concrete") is not True
        or data.get("primary_key") is not primary
        or data.get("is_relation") is not False
        or data.get("remote_field") is not None
        or type(data.get("creation_counter")) is not int
        or type(data.get("name")) is not str
        or type(data.get("column")) is not str
        or type(attname := data.get("attname")) is not str
        or type(descriptor := attrs.get(attname)) is not expected
        or vars(descriptor).get("field") is not field
    ):
        return False
    if "cached_col" not in data:
        return True
    col = data["cached_col"]
    return (
        type(col) is expressions.Col
        and type(values := vars(col)) is dict
        and _COLUMN_HOOKS.isdisjoint(values)
        and values.get("target") is field
        and values.get("output_field") is field
        and type(alias := values.get("alias")) is str
        and alias == model._meta.db_table
    )


_VIRTUAL_LAYOUT = frozenset(
    {
        "__dict__",
        "__getattribute__",
        "__getattr__",
        "__bool__",
        "__eq__",
        "__hash__",
        "name",
        "attname",
        "column",
        "model",
        "concrete",
        "primary_key",
        "is_relation",
        "remote_field",
    }
)


def _unused_relation(field, cls, model, query):
    """A virtual ForeignObject contributes no column to a plain projection.

    Never admit such a field as a resolved expression or lookup path. The
    caller checks each reference and join independently, including on writes.
    """
    if (
        query is None
        or query.select_related is not False
        or query.combinator is not None
        or type(query._filtered_relations) is not dict
        or query._filtered_relations
        or type(mask := query.deferred_loading) is not tuple
        or len(mask) != 2
        or type(mask[0]) not in (frozenset, set)
        or type(mask[1]) is not bool
        or type(query.group_by) not in (NoneType, bool)
        or models.ForeignObject not in cls.__mro__
    ):
        return False
    # A plain ForeignObject contributes no column even if the collector
    # narrows an inherited SELECT to the concrete key. Only simple field
    # masks are safe. A custom relation may redefine mask handling.
    if mask[0] and (
        cls is not models.ForeignObject
        or any(type(key) is not str or "__" in key or key in (field.name, field.attname) for key in mask[0])
    ):
        return False
    ordering = query.extra_order_by or query.order_by
    if not ordering and query.default_ordering is not False:
        ordering = model._meta.ordering
    if type(ordering) not in (list, tuple) or any(type(term) is not str for term in ordering):
        return False
    for base in cls.__mro__:
        if base is models.ForeignObject:
            break
        if not _VIRTUAL_LAYOUT.isdisjoint(vars(base)):
            return False
    data = object.__getattribute__(field, "__dict__")
    return (
        type(data) is dict
        and data.get("model") is model
        and data.get("is_relation") is True
        and data.get("concrete") is False
        and data.get("primary_key") is False
        and data.get("column") is None
        and type(data.get("name")) is str
        and type(data.get("attname")) is str
    )


def _column_metadata(field, cls, model, opts, attrs):
    """No value binding is authorized by this check, even for primary keys."""
    if cls in (models.ForeignKey, models.OneToOneField):
        return _field(field, metadata_target=True) and type(attrs.get(field.attname)) is cls.descriptor_class
    if cls in _FIELDS:
        return False
    if field is opts.pk:
        return _implicit_scalar(field, cls, model, attrs, primary=True)
    return _virtual_scalar(field, cls, model)


def _virtual_scalar(field, cls, model):
    # A virtual field has no column in a default SELECT or INSERT. Inspect
    # stored metadata without touching the application's methods.
    for base in cls.__mro__:
        if base in _GENERATED_OUTPUTS:
            break
        if not _VIRTUAL_LAYOUT.isdisjoint(vars(base)):
            return False
    else:
        return False
    data = object.__getattribute__(field, "__dict__")
    return (
        type(data) is dict
        and data.get("model") is model
        and data.get("concrete") is False
        and data.get("column") is None
        and data.get("is_relation") is False
        and data.get("primary_key") is False
        and type(data.get("name")) is str
        and type(data.get("attname")) is str
    )


def _model(
    model, related, seen, projected=False, *, sql_only=False, filtered=None, query=None, worker_keys=False, columns=None
) -> bool:
    """Check columns that Django can add during compilation, including implicit joins."""
    if type(model) is not ModelBase:
        return False
    attrs = vars(model)
    if (
        not ordinary_options(opts := attrs.get("_meta"))
        or type(opts.parents) is not dict
        or type(related) not in (bool, dict)
    ):
        return False
    # Compound SELECTs and correlated subqueries often share a table.
    # A flat model layout can be validated once in this walk, provided
    # every column passed without a projection- or query-specific grant.
    flat = not related and not opts.parents
    key = (id(model),) if flat else (id(model), id(related), projected, id(query))
    if key in seen:
        return True
    if not flat:
        # Recursive relations need their own cycle check before traversal.
        seen.add(key)
    for parent in opts.parents:
        # A valid parent is a strict ancestor. Preserve diamond inheritance
        # without accepting a cycle in the lock and selection traversal.
        if type(parent) is not ModelBase or parent not in model.__mro__[1:]:
            return False
        if not _model(parent, related is True, seen, sql_only=sql_only, query=query):
            return False
    local = iter(opts.local_fields)
    column_types = (expressions.Col, expressions.ColPairs)
    while (extra := _SCALAR_FIELDS.next_extra(local, attrs, seen, id, column_types)) is not None:
        valid, field = extra
        if not valid:
            return False
        cls = type(field)
        if not _field(field, sql_only=sql_only, metadata=sql_only):
            flat = False
            if (
                sql_only
                and cls is models.ForeignObject
                and _FIELD_HOOKS.isdisjoint(vars(field))
                and _unused_relation(field, cls, model, query)
            ):
                continue
            if (
                sql_only
                and (type(query) is InsertQuery or worker_keys)
                and type(cls) is type
                and _column_metadata(field, cls, model, opts, attrs)
            ):
                continue
            if field is not opts.pk and type(cls) is type and cls not in _FIELDS:
                if sql_only and _implicit_scalar(field, cls, model, attrs, projection=type(query) is Query):
                    if columns is not None:
                        columns.add(id(field))
                    continue
                if (
                    (projected and custom_scalar(field, cls, _FIELDS))
                    or (sql_only and _unused_relation(field, cls, model, query))
                    or (sql_only and _virtual_scalar(field, cls, model))
                ):
                    continue
            return False
        descriptor = cls.forward_related_accessor_class if cls is models.ForeignObject else cls.descriptor_class
        if type(attrs.get(field.attname)) is not descriptor:
            return False
        # A default projection can include JSON and array columns converted on
        # Django's original thread. Recheck explicit references including
        # writes, so a custom codec can never run during loop binding.
        if not sql_only or (cls in _FIELDS and cls is not models.JSONField):
            seen.add(id(field))
        if (
            related is True
            and cls in _RELATIONS
            and not field.null
            and not _model(field.remote_field.model, True, seen, sql_only=sql_only)
        ):
            return False
    if flat:
        seen.add(key)
    if type(related) is dict:
        for name, child in related.items():
            if type(name) is not str or type(child) is not dict:
                return False
            field = _column(opts, name)
            if field is None and filtered and name in filtered:
                target = filtered[name]
            elif field is None:
                target = _reverse_model(model, name)
            elif type(field) in _RELATIONS and id(field) in seen and field.name == name:
                target = field.remote_field.model
            else:
                return False
            if not _model(target, child, seen, sql_only=sql_only):
                return False
    return True


def _insert_model(model, fields, *, concrete=None):
    """Require the concrete field descriptors even on a proxy subclass."""
    if concrete is not None and (
        type(model) is not ModelBase
        or type(opts := vars(model).get("_meta")) is not Options
        or opts.concrete_model is not concrete
    ):
        return False
    proxy = model._meta.proxy
    for base in model.__mro__[:-1]:
        attrs = vars(base)
        if proxy:
            if base is model._meta.concrete_model:
                proxy = False
            elif any(field.attname in attrs for field in fields):
                return False
        if (
            "__getattribute__" in attrs
            or "__setattr__" in attrs
            or ("__dict__" in attrs and type(attrs["__dict__"]) is not GetSetDescriptorType)
        ):
            return False
    return not proxy


def _insert_operands(expression, *, leased=False):
    """Locate scalar queries only in Django's expression input positions."""
    from ._orm_subqueries import scalar_operand  # noqa: PLC0415

    stack = [expression]
    queries = {}
    leaves = []
    visited = set()
    while stack:
        value = stack.pop()
        if id(value) in visited:
            continue
        visited.add(id(value))
        cls = type(value)
        if cls is models.QuerySet:
            # Store the verified plan itself. Only resolve_expression()
            # may replay it while preparing the actual assignment.
            query = scalar_operand(value)
            if query is None:
                return None
            queries[id(value)] = query
        elif type(cls) is type and (inputs := _ORDER_INPUTS.get(cls)):
            if not _ORDER_INPUT_GUARDS[cls].unchanged():
                return None
            data = vars(value)
            if type(data) is not dict:
                return None
            for name in inputs:
                item = data.get(name)
                if name in ("source_expressions", "cases") and type(item) in (list, tuple):
                    stack.extend(item)
                else:
                    stack.append(item)
        else:
            leaves.append(value)
    # A QuerySet can appear twice, once as a scalar expression and once as
    # opaque data inside Value or RawSQL. Never authorize that second use.
    if queries and any(not safe_value(item, sql_only=True, leased=leased) for item in leaves):
        return None
    return queries


def _file_method(name):
    # File lives in django.core. The usual hook guard accepts only django.db methods.
    method = vars(file_base.File).get(name)
    if (
        type(method) is FunctionType
        and method.__globals__ is vars(file_base)
        and method.__code__.co_qualname == f"File.{name}"
    ):
        return method
    return object()


_FILE_EXPRESSIONS = frozenset(("as_sql", "resolve_expression", "prepare_database_save"))
_FILE_PATH_GUARD = _core._OrmGuard(
    (
        *django_hooks(
            (ImageFieldFile,),
            (*_FILE_EXPRESSIONS, "__getattribute__", "__getattr__", "name", "_committed", "_file", "field", "instance"),
        ).values(),
        *django_hooks((FileDescriptor, ImageFileDescriptor), ("__getattribute__", "__get__", "field")).values(),
        *django_hooks((models.ImageField,), ("__getattribute__", "attname", "model")).values(),
        constants(models.FileField, attr_class=FieldFile, descriptor_class=FileDescriptor),
        constants(models.ImageField, attr_class=ImageFieldFile, descriptor_class=ImageFileDescriptor),
        # On 5.2 and 6.0, FieldFile inherits File.__bool__.
        constants(FieldFile, __bool__=original(FieldFile, "__bool__"))
        if VERSION >= (6, 1)
        else constants(FieldFile, ("__bool__",)),
        constants(ImageFile, ("__bool__",)),
        constants(ImageFieldFile, ("__bool__",)),
        *(constants(cls, ("__str__",)) for cls in ImageFieldFile.__mro__[:-1] if cls is not file_base.File),
        constants(file_base.File, __str__=_file_method("__str__"), __bool__=_file_method("__bool__")),
    )
)


def _committed_path(field, value, obj=None):
    """Allow the ordinary path conversion only after Django has handled any file I/O."""
    from . import _orm_native  # noqa: PLC0415

    cls = type(field)
    if not _orm_native.enabled or not _FILE_PATH_GUARD.unchanged():
        return False
    if cls is models.FileField and type(value) is FieldFile:
        descriptor_type = FileDescriptor
    elif cls is models.ImageField and type(value) is ImageFieldFile:
        descriptor_type = ImageFileDescriptor
    else:
        return False
    data = vars(value)
    attrs = vars(field)
    return (
        type(data) is dict
        and data.get("_committed") is True
        and type(attrs) is dict
        and data.get("_file", False) is None
        and (type(path := data.get("name", False)) is str or path is None)
        and data.get("field") is field
        and (obj is None or data.get("instance") is obj)
        and _FILE_EXPRESSIONS.isdisjoint(data)
        and attrs.get("width_field") is None
        and attrs.get("height_field") is None
        and "attr_class" not in attrs
        and type(model := attrs.get("model")) is ModelBase
        and (obj is None or type(obj) is model)
        and type(name := attrs.get("attname")) is str
        and type(descriptor := vars(model).get(name)) is descriptor_type
        and vars(descriptor).get("field") is field
    )


def recheck_file_write(compiler):
    """A pending upload or a new descriptor can replace a path while the pool opens."""
    return _FILE_PATH_GUARD.unchanged() and can_compile(compiler)


def _insert(query, pending, *, sql_only, leased=False) -> bool:
    model = query.model
    if type(query.objs) not in (list, tuple) or type(query.fields) not in (list, tuple):
        return False
    null_only = None
    file_paths = False
    for field in query.fields:
        # Never construct a file wrapper or save an upload on the loop.
        if type(field) in _FILE_FIELDS:
            if not sql_only:
                return False
            file_paths = True
        # INSERT pre_save() and per-column preparation for UNNEST remain
        # on the worker for fields with an explicit codec. Its resulting
        # Jsonb parameters are checked separately before loop dispatch.
        if not _field(field, sql_only=sql_only) or (
            type(field) is models.JSONField and vars(field).get("encoder") is not None
        ):
            if not sql_only or not _field(field, sql_only=True, metadata=True):
                return False
            # Plain None invokes neither a JSON codec nor an array element
            # converter. Expressions such as Value(None) can use either.
            if null_only is None:
                null_only = set()
            null_only.add(field.attname)
        if type(field).pre_save is not _PRE_SAVE.get(type(field), _PRE_SAVE[models.Field]):
            return False
    if not _insert_model(model, query.fields):
        return False
    accepted = None
    for obj in query.objs:
        cls = type(obj)
        if cls is not model:
            # Bulk inserts may mix a proxy and instances of its backing
            # model. Both must use exactly the same concrete descriptors.
            if not sql_only or type(cls) is not ModelBase:
                return False
            if accepted is None:
                accepted = set()
            if cls not in accepted:
                if not _insert_model(cls, query.fields, concrete=model._meta.concrete_model):
                    return False
                accepted.add(cls)
        data = vars(obj)
        if type(data) is not dict:
            return False
        for field in query.fields:
            if field.attname not in data:
                return False
            value = data[field.attname]
            if file_paths and type(field) in _FILE_FIELDS:
                if not _committed_path(field, value, obj):
                    return False
                if type(leased) is _DispatchChecks:
                    leased.recheck_files = True
                continue
            if null_only and field.attname in null_only and value is not None:
                return False
            if _PREPARE_DEFAULTS and type(value) is expressions.DatabaseDefault:
                # Earlier Django resolves an explicit child before DEFAULT
                # can replace it. A user-supplied expression may fail that
                # validation even on a field with a declared default.
                child = vars(value).get("expression")
                if type(child) is not expressions.Value and child is not vars(field).get("_db_default_expression"):
                    return False
            if (
                sql_only
                and type(type(value)) is type
                and (type(value) is models.QuerySet or _ORDER_INPUTS.get(type(value)))
            ):
                operands = _insert_operands(value, leased=leased)
                if operands is None:
                    return False
                if operands:
                    if not safe_value(value, sql_only=True, leased=leased, _order_refs=operands):
                        return False
                    continue
            pending.append(value)
    return True


_LINK_LOOKUPS = _LOOKUP_HOOKS | {"get_transform"}
_Q_IDENTITY = vars(models.Q).get("identity")
_Q_DESCRIPTOR = vars(_Q_IDENTITY) if type(_Q_IDENTITY) is cached_property else {}
_FILTERED_HOOKS = _core._OrmGuard(
    (
        constants(
            vars(models.Q),
            __eq__=original(models.Q, "__eq__"),
            __hash__=original(models.Q, "__hash__"),
            identity=_Q_IDENTITY if type(_Q_IDENTITY) is cached_property else None,
        ),
        constants(_Q_DESCRIPTOR, func=_native(_Q_DESCRIPTOR.get("func"))),
        *django_hooks((ManyToOneRel, OneToOneRel, ManyToManyRel), ("get_lookup", "get_transform")).values(),
        *django_hooks(
            (models.FilteredRelation,),
            ("__getattribute__", "__init__", "clone", "resolve_expression", "relabeled_clone", "__eq__", "as_sql"),
        ).values(),
        *django_hooks(
            (Query,), ("_add_q", "build_filter", "build_lookup", "solve_lookup_type", "names_to_path", "setup_joins")
        ).values(),
    )
)


def _filtered_data(relation):
    if type(relation) is not models.FilteredRelation:
        return None
    data = vars(relation)
    if (
        type(data) is not dict
        or data.keys() != {"relation_name", "alias", "condition", "resolved_condition"}
        or type(data["alias"]) is not str
        or type(data["relation_name"]) is not str
        or type(data["condition"]) is not models.Q
    ):
        return None
    return data


def generic_join(relation, *, deferred=None):
    """Provide a content-type column and key only for a stock join."""
    cls = type(relation)
    if type(cls) is not type or cls in _RELATIONS or cls in (ManyToOneRel, OneToOneRel, ForeignObjectRel):
        return None
    info = content_type_join(relation, deferred=deferred)
    if info is None:
        return None
    from ._orm_resolved_lookups import LOOKUP_GUARDS  # noqa: PLC0415

    forward, field, pk = info
    guard = LOOKUP_GUARDS[related_lookups.RelatedExact]
    if (
        guard is None
        or not guard.unchanged()
        or not _field(field)
        or type(field.column) is not str
        or len(field.to_fields) != 1
        or _column(field.remote_field.model._meta, field.to_fields[0]) is not field.remote_field.model._meta.pk
        or _registered(field, "exact") is not related_lookups.RelatedExact
    ):
        return None
    return forward, field.column, pk


def _generic_target(opts, name, field):
    reverse = field is None
    if reverse:
        related = vars(opts).get("fields_map")
        if type(related) is not dict or (field := related.get(name)) is None:
            return None
    join = generic_join(field)
    if join is None or join[0] is not reverse or (path := ordering_path(field, reverse)) is None:
        return None
    start, end, object_id = path
    if (
        start is not opts
        or not _field(start.pk)
        or not _field(end.pk)
        or not _field(object_id)
        or object_id.model is not (start if reverse else end).model
    ):
        return None
    return end.model


def _join_parts(data, pending, *, resolved=False):
    for name, item in data.items():
        if resolved and name == "filtered_relation":
            continue
        if name == "join_field" and generic_join(item) is not None:
            continue
        pending.append(item)


def _resolved_filters(query, relations, ordering, pending, seen):
    """Inspect the ON clauses already resolved by Django for a fixed SELECT.

    FilteredRelation retains its original Q for join reuse. Once there are
    no paths to resolve, only resolved_condition contributes to the SQL.
    The original Q may still contain a model instance or an unresolved F.
    """
    if (
        type(query) is not Query
        or query.select_related is not False
        or query.combinator is not None
        or type(query.alias_map) is not dict
        or type(query.distinct_fields) is not tuple
        or query.distinct_fields
        or type(mask := query.deferred_loading) is not tuple
        or len(mask) != 2
        or type(mask[0]) is not frozenset
        or mask[0]
        or type(ordering) not in (tuple, list)
    ):
        return False
    for term in ordering:
        if type(term) is expressions.OrderBy and _ORDER_HOOKS.unchanged():
            term = vars(term).get("expression")
        if type(term) is expressions.F and _ORDER_HOOKS.unchanged():
            term = vars(term).get("name")
        if type(term) is not str or term.removeprefix("-") not in query.annotations:
            return False
    return _filtered_joins(query, relations, pending, seen, late=False)


def _filtered_joins(query, relations, pending, seen, *, late):
    """Check every live ON condition independently of the original Q."""
    if (
        type(query.alias_map) is not dict
        or not _standard_sql(Join, seen)
        or not _standard_sql(models.FilteredRelation, seen)
    ):
        return False
    sources = {}
    for alias, source in relations.items():
        data = _filtered_data(source)
        if type(alias) is not str or data is None or data["alias"] != alias or data["resolved_condition"] is not None:
            return False
        sources[alias] = data
    # Chained filter() calls over a multi-valued relation can retain the
    # same original Q while allocating a distinct table alias for each JOIN.
    unresolved = set(sources) if not late else None
    nodes = []
    for alias, join in query.alias_map.items():
        if type(alias) is not str:
            return False
        if type(join) is not Join or (relation := vars(join).get("filtered_relation")) is None:
            nodes.append(join)
            continue
        data = _filtered_data(relation)
        if (
            data is None
            or not _SQL_HOOKS.isdisjoint(vars(join))
            or (source := sources.get(data["alias"])) is None
            or source["condition"] is not data["condition"]
            or source["relation_name"] != data["relation_name"]
            or type(data["resolved_condition"]) is not WhereNode
        ):
            return False
        if unresolved is not None:
            unresolved.discard(data["alias"])
        _join_parts(vars(join), nodes, resolved=True)
        nodes.append(data["resolved_condition"])
    if unresolved:
        return False
    pending.extend(nodes)
    return True


def _filtered_link(model, name, target, lookup, seen, *, null):
    """Resolve the field behind a lookup on the relation itself."""
    field = _column(model._meta, name)
    reverse = field is None
    if reverse:
        related = vars(model._meta).get("fields_map")
        if (
            type(related) is not dict
            or (rel := related.get(name)) is None
            or type(type(rel)) is not type
            or not _LINK_LOOKUPS.isdisjoint(vars(rel))
        ):
            return None
        field = vars(rel).get("field")
    if type(field) is models.ManyToManyField:
        # _many_target already checked both cached through-field names.
        cache = "_m2m_name_cache" if reverse else "_m2m_reverse_name_cache"
        field = _column(field.remote_field.through._meta, vars(field).get(cache))
        reverse = False
    if type(field) is models.ForeignKey or type(field) is models.OneToOneField:
        if (
            not _field(field)
            or not _checked_lookup(field, lookup, _registered(field, lookup), seen, null=null, ordering=True)
            or len(field.to_fields) != 1
        ):
            return None
        return target._meta.pk if reverse else _column(target._meta, field.to_fields[0])
    # GenericRel delegates lookup registration to the GenericRelation.
    package = "django.contrib.contenttypes."
    if (
        not _orm_contrib.standard(type(field), "fields", ("GenericRelation",), _LINK_LOOKUPS, package=package)
        or not _orm_contrib.standard(
            type(field.remote_field), "fields", ("GenericRel",), _LINK_LOOKUPS, package=package
        )
        or not _LINK_LOOKUPS.isdisjoint(vars(field))
        or not _LINK_LOOKUPS.isdisjoint(vars(field.remote_field))
        or not _order_lookup_class(_registered(field, lookup), seen)
        or (null and lookup == "exact" and not _order_lookup_class(_registered(field, "isnull"), seen))
    ):
        return None
    return target._meta.pk


def _filtered_instance(model, parts, value, key):
    """Only inspect the stored key used by a related equality or IN lookup."""
    from . import _orm_relations  # noqa: PLC0415

    cls = type(value)
    if not ordinary_options(opts := vars(cls).get("_meta")):
        return False
    if key is None:
        if (
            model is None
            or not parts
            or (len(parts) != 1 and parts[1:] not in (["exact"], ["in"]))
            or not _field(field := _column(model._meta, parts[0]))
            or type(field) not in (models.ForeignKey, models.OneToOneField)
            or field.remote_field.model is not cls
            or len(field.to_fields) != 1
        ):
            return False
        key = _column(opts, field.to_fields[0])
    if (
        cls.__bases__ != (models.Model,)
        or not _field(key)
        or key.model is not cls
        or not _orm_relations._INSTANCE_CHECKS.unchanged()
        or not _orm_relations._INSTANCE_OVERRIDES.isdisjoint(vars(cls))
        or any(name in vars(cls) for name in ("pk", "__eq__", "__hash__", "__iter__"))
    ):
        return False
    # Unrelated virtual fields (e.g. a GenericRelation) don't participate
    # in normalization. A deferred to_field, however, would perform I/O.
    return _field(opts.pk) and _orm_relations._loaded_scalars((value,), key, cls, vars(opts)) is not None


class _FilteredPaths:
    """Late ON conditions are resolved against both the root and joined tables."""

    def __init__(self, query):
        self.query = query
        self.targets = {}
        self.owner = False

    def operand(self, value, alias, target, owner=None, parts=(), key=None):
        if type(type(value)) is type and type(value) in (list, tuple, set, frozenset):
            return all(self._item(item, alias, target, owner, parts, key) for item in value)
        if type(value) is range:
            self.owner = True
            return bool(parts and parts[-1] in ("in", "range"))
        return self._item(value, alias, target, owner, parts, key)

    def _item(self, value, alias, target, owner, parts, key):
        cls = type(value)
        if type(cls) is ModelBase:
            # Keep a model instance and the normalization of its loaded
            # foreign key on the thread which constructed the Query.
            if not _filtered_instance(owner, parts, value, key):
                return False
            self.owner = True
            return True
        if type(cls) is not type:
            return False
        if cls in _SCALARS:
            return True
        if cls in (dt.datetime, dt.time, dict):
            return safe_value(value)
        if cls not in _ORDER_INPUTS and cls is not expressions.F:
            return False
        query = self.query
        # A field permitted as dormant projection metadata can still have
        # a custom get_col() when an F() names it explicitly.
        refs = _order_references(value, query.model, query.annotations, all_fields=True)
        if refs is None or not safe_value(value, sql_only=True, _order_refs=refs):
            return False
        if refs:
            filtered = {**self.targets, alias: target}
            if any(type(name) is not str for name in refs.values()) or not _ordering(
                query.model, tuple(refs.values()), [], set(), query.annotations, query, filtered, sql_only=True
            ):
                return False
            if any("__" in name for name in refs.values()):
                self.owner = True
        return True


def _filtered_target(model, alias, relation, seen, paths=None):
    """Check the paths and lookups Django would resolve while adding a filtered join."""
    data = _filtered_data(relation)
    if data is None or data["alias"] != alias or data["resolved_condition"] is not None:
        return None
    # A nested FilteredRelation can constrain a field on any earlier
    # table in its path. Only the full prefix gets rewritten to the alias.
    path = data["relation_name"].split("__")
    targets = [model]
    for name in path:
        current = targets[-1]
        field = _column(current._meta, name)
        if len(targets) == 1 and paths is not None and name in paths.targets:
            target = paths.targets[name]
        elif field is None or type(field) is models.ManyToManyField:
            target = _reverse_related_model(current, name)
            if target is None and paths is not None and field is None:
                target = _generic_target(current._meta, name, field)
        elif type(type(field)) is type and type(field) in _RELATIONS and _field(field) and field.name == name:
            target = field.remote_field.model
        elif paths is not None:
            target = _generic_target(current._meta, name, field)
        else:
            return None
        if type(target) is not ModelBase or type(vars(target).get("_meta")) is not Options:
            return None
        targets.append(target)
    pending = [data["condition"]]
    visited = set()
    while pending:
        node = pending.pop()
        if type(node) is models.Q:
            attrs = vars(node)
            if (
                id(node) in visited
                or type(attrs) is not dict
                or not attrs.keys() <= {"children", "connector", "negated", "identity"}
                or type(attrs.get("children")) is not list
                or type(attrs.get("negated")) is not bool
                or type(attrs.get("connector")) is not str
                or attrs["connector"] not in ("AND", "OR", "XOR")
            ):
                return None
            visited.add(id(node))
            pending.extend(attrs["children"])
            continue
        if type(node) is not tuple:
            if (
                paths is None
                or type(type(node)) is not type
                or type(node) not in _ORDER_INPUTS
                or not paths.operand(node, alias, targets[-1])
            ):
                return None
            continue
        if len(node) != 2 or type(node[0]) is not str:
            return None
        key, value = node
        parts = key.split("__")
        link = None
        if paths is not None:
            if key == data["relation_name"]:
                link = "exact"
            elif (
                len(parts) == 2
                and parts[0] == alias
                and parts[1] in ("isnull", "in", "exact", "gt", "gte", "lt", "lte")
                and _column(targets[-1]._meta, parts[1]) is None
            ):
                link = parts[1]
        if link is not None:
            # Django rewrites relation__lookup to alias__lookup. An exact
            # comparison against the original relation retains its name.
            column = _filtered_link(targets[-2], path[-1], targets[-1], link, seen, null=value is None)
            if column is None or not paths.operand(value, alias, targets[-1], parts=(link,), key=column):
                return None
            continue
        if parts[0] == alias:
            owner = targets[-1]
            parts = parts[1:]
        else:
            index = 0
            while index < min(len(path), len(parts) - 1) and path[index] == parts[index]:
                index += 1
            owner = targets[index]
            parts = parts[index:]
        scalar = type(type(value)) is type and type(value) in _SCALARS
        if not parts or not _lookup(owner, "__".join(parts), seen, null=value is None, ordering=paths is not None):
            return None
        if not scalar and (paths is None or not paths.operand(value, alias, targets[-1], owner, parts)):
            return None
    return targets[-1]


def _masked_literals(query, ordering, pending):
    """A fixed SELECT never prepares a Value used only by a hidden alias.

    A value expanded into a predicate or another expression is still walked
    at that occurrence. Never mark hidden expressions or their fields seen.
    """
    mask = vars(query).get("annotation_select_mask")
    if (
        type(mask) is not set
        or query.selected is not None
        or query.group_by is not None
        or query.combinator is not None
        or query.select_related is not False
        or query.subquery is not False
        or query.select_for_update is not False
        or ordering
        or query.distinct_fields
        or query.extra
        or type(query._filtered_relations) is not dict
        or query._filtered_relations
        or any(type(name) is not str for name in mask)
        or any(type(name) is not str for name in query.annotations)
    ):
        return False
    for name, expression in query.annotations.items():
        if name in mask or type(expression) is not expressions.Value:
            pending.append(expression)
    return True


def _single_table_update(data):
    # A single-table UPDATE does not issue a locking SELECT. A foreign key
    # comparison may have a trimmed join whose alias has zero references.
    if type(values := data.get("values")) is not list or not values:
        return False
    aliases = data.get("alias_map")
    if type(aliases) is not dict:
        return False
    if len(aliases) <= 1:
        return True
    refs = data.get("alias_refcount")
    if type(refs) is not dict or any(type(name) is not str for name in refs):
        return False
    names = iter(aliases)
    next(names)  # base table
    return all(type(name) is str and type(count := refs.get(name)) is int and count == 0 for name in names)


class _DispatchChecks:
    """Collect requirements during the original query walk, including nested operands."""

    __slots__ = ("lease", "recheck_files")

    def __init__(self, local):
        self.lease = local
        self.recheck_files = False


def _query(query, pending, seen, sql_only, *, leased=False, worker_keys=False, outer_select=False) -> bool:
    cls = type(query)
    # _standard_sql() records the exact Query class after its first
    # guard. Only class hooks are shared. Inspect each instance below.
    if cls not in seen and (
        not _QUERY_GUARDS[cls].unchanged()
        or not _standard_sql(cls, seen)
        or not _standard_sql(_COMPILERS[cls], seen)
        or not _standard_sql(expressions.Col, seen)
    ):
        return False
    start = len(pending)
    data = vars(query)
    if (
        type(data) is not dict
        or not _QUERY_METHODS.isdisjoint(data)
        or "join_class" in data
        or "base_table_class" in data
        or type(query.annotations) is not dict
        or type(query.extra_order_by) not in (tuple, list)
        or type(query.order_by) not in (tuple, list)
    ):
        return False
    if query.select_for_update is not False:
        if query.select_for_update is not True:
            return False
        if leased is not True and (cls is not UpdateQuery or not _single_table_update(data)):
            if type(leased) is not _DispatchChecks:
                return False
            # Keep walking. A later hook or invalid operand must still veto
            # native compilation, even after finding a locking subquery.
            leased.lease = True
    ordering = query.extra_order_by or query.order_by
    filtered = None
    resolved_filters = False
    columns = None
    if query.model is None:
        # Django uses a SELECT without a model for expression checks.
        if cls is not Query or query.select_related is not False:
            return False
    else:
        if type(query.model) is not ModelBase or type(opts := vars(query.model).get("_meta")) is not Options:
            return False
        # INSERT, UPDATE, and DELETE don't apply Meta.ordering. In
        # particular a parent save must not inspect unrelated order hooks.
        if cls is Query and not ordering and query.default_ordering is not False:
            ordering = () if opts.ordering is None else opts.ordering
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
        )
        if projected:
            for term in ordering:
                if type(term) is not str:
                    projected = False
                    break
        relations = data.get("_filtered_relations")
        if type(relations) is dict and relations and standard_q() and _FILTERED_HOOKS.unchanged():
            resolved_filters = sql_only and _resolved_filters(query, relations, ordering, pending, seen)
            if not resolved_filters:
                paths = _FilteredPaths(query) if sql_only and cls is Query and _ORDER_CONDITIONS.unchanged() else None
                filtered = paths.targets if paths is not None else {}
                for alias, relation in relations.items():
                    if type(alias) is not str:
                        continue
                    if (target := _filtered_target(query.model, alias, relation, seen, paths)) is not None:
                        filtered[alias] = target
                if paths is not None and paths.owner:
                    if (
                        len(filtered) != len(relations)
                        or not worker_filter()
                        or not _filtered_joins(query, relations, pending, seen, late=True)
                    ):
                        return False
                    resolved_filters = True
        if projected and outer_select:
            columns = set()
        if not _model(
            query.model,
            query.select_related,
            seen,
            projected,
            sql_only=sql_only,
            filtered=filtered,
            query=query,
            worker_keys=worker_keys,
            columns=columns,
        ):
            return False
    if type(query.extra) is not dict or not _ordering(
        query.model, ordering, pending, seen, query.annotations, query, filtered=filtered, sql_only=sql_only
    ):
        return False
    if not _ordering(
        query.model, query.distinct_fields, pending, seen, query.annotations, filtered=filtered, sql_only=sql_only
    ):
        return False
    if query.combinator is not None and not _combined_paths(query, ordering, pending, sql_only):
        return False
    if cls is InsertQuery and not _insert(query, pending, sql_only=sql_only, leased=leased):
        return False
    if cls is UpdateQuery:
        if type(query.values) is not list or type(query.related_updates) is not dict or query.related_updates:
            return False
        for change in query.values:
            if type(change) is not tuple or len(change) != 3:
                return False
            field, owner, value = change
            # A proxy UPDATE records its concrete table in add_update_values().
            if (
                owner is not None
                and owner is not query.model
                and (not sql_only or opts.proxy is not True or owner is not opts.concrete_model)
            ):
                return False
            if sql_only and (type(value) is FieldFile or type(value) is ImageFieldFile):
                if not _committed_path(field, value):
                    return False
                if type(leased) is _DispatchChecks:
                    leased.recheck_files = True
                pending.append(field)
                continue
            if sql_only and type(type(value)) is ModelBase:
                from ._orm_relations import loaded_assignment  # noqa: PLC0415

                if not _field(field) or (value := loaded_assignment(field, value)) is None:
                    return False
            elif (
                owner is None
                and sql_only
                and type(type(value)) is type
                and (type(value) is models.QuerySet or _ORDER_INPUTS.get(type(value)))
            ):
                # Parent updates reach the compiler before add_update_fields()
                # has resolved scalar query operands. Authorize only the
                # corresponding expression positions on this concrete table.
                operands = _insert_operands(value, leased=leased)
                if operands is None:
                    return False
                if operands:
                    if not any(field is local for local in opts.local_fields) or not safe_value(
                        value, sql_only=True, leased=leased, _order_refs=operands
                    ):
                        return False
                    pending.append(field)
                    continue
            pending.extend((field, value))
    # Keep every unknown argument visible to the expression walk. Select
    # the few special attributes by name instead of testing each rule for
    # every item on a Django Query. A shallow copy preserves key order.
    inputs = data.copy()
    inputs.pop("model", None)
    inputs.pop("values", None)
    inputs.pop("objs", None)
    # The ordering check traversed related F() paths with this model.
    # A generic expression walk cannot distinguish fields from transforms.
    if inputs.get("order_by") is ordering:
        inputs.pop("order_by", None)
    if inputs.get("extra_order_by") is ordering:
        inputs.pop("extra_order_by", None)
    if resolved_filters:
        inputs.pop("_filtered_relations", None)
        inputs.pop("alias_map", None)
    if columns and type(selection := inputs.get("select")) is tuple:
        operands = []
        for expr in selection:
            attrs = vars(expr) if type(expr) is expressions.Col else None
            if (
                type(attrs) is dict
                and id(target := attrs.get("target")) in columns
                and attrs.get("output_field") is target
                and _COLUMN_HOOKS.isdisjoint(attrs)
                and _SQL_HOOKS.isdisjoint(attrs)
            ):
                if not _column_arguments(attrs, operands):
                    return False
            else:
                operands.append(expr)
        inputs["select"] = operands
    if outer_select and inputs.get("annotations"):
        operands = []
        if _masked_literals(query, ordering, operands):
            inputs["annotations"] = operands
    if cls is Query and sql_only:
        # Query.chain(Query) retains the parent assignments while selecting
        # the IDs for a multi-table update. A SELECT never reads them.
        inputs.pop("related_updates", None)
    if cls is InsertQuery:
        # _insert verified these fields against each object's values.
        inputs.pop("fields", None)
    # A selected subquery caches its converter on the Query itself.
    if "convert_value" in inputs and not _django_converter(inputs.pop("convert_value")):
        return False
    pending.extend(inputs.values())
    # Keep Python's specialized field, relation and conversion checks.
    return _TREE_GUARD.compact(pending, start, seen, _django_converter)


def number_owner(cls, scalar):
    """psycopg 3.3.11 moved each numeric constructor to a shared base."""
    wrappers = sys.modules.get("psycopg._wrappers")
    if wrappers is None or vars(wrappers).get(cls.__name__) is not cls:
        return None
    base = cls.__base__
    if base is scalar:
        return cls
    name = "_IntWrapper" if scalar is int else "_FloatWrapper"
    if base is vars(wrappers).get(name) and base.__bases__ == (scalar,):
        return base
    return None


def _driver_number(cls, database) -> bool:
    """Typed PostgreSQL parameters are scalars, including inside UNNEST arrays."""
    if not issubclass(cls, (int, float)):
        return False
    numeric = database.types.numeric
    if cls is numeric.Int4 or cls is numeric.Int8 or cls is numeric.Int2:
        return number_owner(cls, int) is not None
    if cls is numeric.Float4 or cls is numeric.Float8:
        return number_owner(cls, float) is not None
    return False


def _prepared_array_lhs(cls, data, pending, seen):
    """An array constructor already holds the results of element preparation."""
    if (
        cls.__name__ not in ("ArrayExact", "ArrayContains", "ArrayContainedBy", "ArrayOverlap")
        or type(lhs := data.get("lhs")) is not expressions.Col
        or type(data.get("rhs")) is not expressions.Func
        or type(data.get("bilateral_transforms")) is not list
        or data["bilateral_transforms"]
        or not _standard_sql(expressions.Col, seen)
    ):
        return False
    attrs = vars(lhs)
    if type(attrs) is not dict or not _COLUMN_HOOKS.isdisjoint(attrs):
        return False
    target = attrs.get("target")
    if (
        attrs.get("output_field") is not target
        or not _orm_contrib.standard(type(target), "fields.array", ("ArrayField",), _ARRAY_FIELD_HOOKS)
        or not _field(target, sql_only=True, metadata=True)
    ):
        return False
    return _column_arguments(attrs, pending)


def _column_arguments(attrs, pending):
    # Only this Col occurrence needs metadata. Never mark the column or
    # field seen. A predicate may still need to prepare a bound value.
    for key, item in attrs.items():
        if key == "convert_value":
            if not _django_converter(item):
                return False
        elif key not in ("target", "output_field", "_constructor_args", "identity"):
            pending.append(item)
    return True


# Ordinary TextChoices, IntegerChoices and their stdlib bases are also
# PostgreSQL parameters. Preserve the member (including its adapter type)
# instead of replacing it with .value. Reject mixed-in or modified behavior.
_ENUM_BASES = (models.TextChoices, models.IntegerChoices, StrEnum, IntEnum, IntFlag)
_ENUM_STATE = frozenset(("_value_", "_name_", "__objclass__", "_sort_order_", "_label_"))
_LITERAL_HOOKS = _SQL_HOOKS | {
    "__class__",
    "__bool__",
    "__bytes__",
    "__iter__",
    "get_group_by_cols",
    "contains_aggregate",
    "contains_over_clause",
    "contains_column_references",
    "output_field",
    "prepare_database_save",
}
_SCALAR_METHODS = (frozenset(vars(str)) | vars(int).keys()) - {
    "__doc__",
    "__new__",
    "__str__",
    "__format__",
    "__repr__",
}
_FLAG_OPS = {
    name: "Flag." + name.replace("__r", "__")
    for name in ("__and__", "__or__", "__xor__", "__rand__", "__ror__", "__rxor__", "__invert__")
}
_FLAG_METHODS = _SCALAR_METHODS - _FLAG_OPS.keys()
_FLAG_HOOKS = _LITERAL_HOOKS - {"__bool__", "__iter__"}
_FLAG_STATE = _ENUM_STATE | {"_inverted_"}


def _flag_operators(cls):
    # EnumType installs Flag's bitwise operators on every IntFlag subclass.
    # User replacements must not be mistaken for those generated methods.
    if type(enum.Flag) is not EnumType or not _FLAG_HOOKS.isdisjoint(vars(enum.Flag)):
        return False
    member, integer, flag = vars(cls), vars(IntFlag), vars(enum.Flag)
    for name, expected in _FLAG_OPS.items():
        method = flag.get(name)
        if (
            type(method) is not FunctionType
            or method is not member.get(name)
            or method is not integer.get(name)
            or method.__globals__ is not vars(enum)
            or method.__code__.co_qualname != expected
        ):
            return False
    return True


def _enum_literal(value, cls):
    if type(cls) is not EnumType and type(cls) is not ChoicesType:
        return False
    mro = type.__getattribute__(cls, "__mro__")
    direct = mro[1]
    if not any(direct is base for base in _ENUM_BASES) or mro[1:] != direct.__mro__:
        return False
    text = direct is models.TextChoices or direct is StrEnum
    scalar = str if text else int
    string = str.__str__ if text else int.__repr__
    if direct is IntFlag and not _flag_operators(cls):
        return False
    methods = _FLAG_METHODS if direct is IntFlag else _SCALAR_METHODS
    # Inspect live dictionaries before reading member state. Enum installs
    # the scalar format and string slots, including on the concrete class.
    for base in mro:
        if base is scalar:
            break
        attrs = type.__getattribute__(base, "__dict__")
        if (
            not _LITERAL_HOOKS.isdisjoint(attrs)
            or not methods.isdisjoint(attrs)
            or attrs.get("__str__", string) is not string
            or attrs.get("__format__", scalar.__format__) is not scalar.__format__
            or (base is cls and "__repr__" in attrs)
            or ("__dict__" in attrs and type(attrs["__dict__"]) is not GetSetDescriptorType)
        ):
            return False
    data = object.__getattribute__(value, "__dict__")
    if type(data) is not dict or type(data.get("_value_")) is not scalar:
        return False
    if direct is IntFlag:
        # Flag._missing_ builds combined members without __objclass__.
        # Flag.__invert__ caches the inverse on the original member.
        return (
            data.keys() <= _FLAG_STATE
            and data.get("__objclass__", cls) is cls
            and type(data.get("_name_")) in (str, NoneType)
            and type(data.get("_inverted_", value)) is cls
        )
    return data.keys() <= _ENUM_STATE and data.get("__objclass__") is cls


_STRING_METHODS = ((SafeString, ("__str__", "__add__")), (SafeData, ("__html__",)))
_STRING_METADATA = CLASS_METADATA | {"__slots__"}


def _standard_safe_string():
    # Template literals are SafeString instances. They carry no extra data.
    # Recheck both mutable bases so even a descriptor installed before Bolt
    # imported them cannot run when Django prepares the parameter.
    if SafeString.__mro__ != (SafeString, str, SafeData, object):
        return False
    for cls, methods in _STRING_METHODS:
        attrs = vars(cls)
        if attrs.keys() - _STRING_METADATA - set(methods):
            return False
        for name in methods:
            method = attrs.get(name)
            if (
                type(method) is not FunctionType
                or method.__globals__ is not vars(safestring)
                or method.__qualname__ != f"{cls.__name__}.{name}"
            ):
                return False
    return True


def safe_value(
    value: Any, *, database=None, sql_only=False, leased=False, worker_keys=False, worker_field=None, _order_refs=None
) -> bool:
    """Walk arguments, including nested queries and expressions.

    With sql_only, the original Django thread retains result conversion.
    """
    if type(type(value)) is type and type(value) in _SCALARS:
        return True
    outer_select = value if sql_only and type(value) is Query else None
    bulk = sql_only and type(value) is UpdateQuery
    # Only a checked worker SELECT can leave an application's primary key
    # in the column layout. The grant never extends to a nested query.
    key_query = None
    if worker_keys or worker_field is not None:
        if not sql_only or type(value) is not Query or asyncio._get_running_loop() is not None:
            return False
        if worker_keys:
            key_query = value
    # A resolved SELECT is already a Query. Start with its own rule
    # and reserve the generic walk for operands returned by the guard.
    if outer_select is not None and database is None:
        pending = []
        seen = {id(value)}
        if not _query(value, pending, seen, sql_only, leased=leased, worker_keys=value is key_query, outer_select=True):
            return False
    else:
        pending = [value]
        seen = set()
    while pending:
        value = pending.pop()
        cls = type(value)
        if type(cls) is not type and cls is not models.AutoField:
            if database is None and (cls is OnConflict or cls is expressions.WindowFrameExclusion):
                continue
            if _enum_literal(value, cls):
                continue
            return False
        # Most containers on a new Query are empty. Skip them before
        # adding any entries to the cycle detector.
        if cls in _SCALARS or (cls in _CONTAINERS and not value):
            continue
        if cls is SafeString and _standard_safe_string():
            continue
        if cls in _orm_ip.ADDRESSES:
            if not _orm_ip.literal(value, database, _LITERAL_HOOKS):
                return False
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
            if not _orm_json_encoder.ordinary_parameter(value):
                return False
            pending.append(value.obj)
        elif database is not None and cls is database.Binary:
            pending.append(value.obj)
        elif cls in _FIELDS:
            if not _field(value, sql_only=sql_only and cls is models.GeneratedField) and not (
                worker_field is not None and worker_field(value)
            ):
                return False
        elif cls is models.QuerySet and _order_refs is not None:
            # A native operand has already passed the live plan checks. A
            # stored Django Query still needs the full expression walk.
            from ._orm_native import _Pending  # noqa: PLC0415

            query = _order_refs.get(key)
            if (type(query) is not Query and type(query) is not _Pending) or vars(value).get("_query") is not query:
                return False
            if type(query) is Query:
                pending.append(query)
        elif cls in _COMPILERS:
            if not _query(
                value,
                pending,
                seen,
                sql_only,
                # A subquery uses the same connection as the outer statement.
                leased=leased,
                worker_keys=value is key_query,
                outer_select=value is outer_select,
            ):
                return False
        elif bulk and cls in _orm_bulk_expressions.KINDS:
            data = vars(value)
            if type(data) is not dict or not _SQL_HOOKS.isdisjoint(data):
                return False
            if not _orm_bulk_expressions.checked_inputs(value, data, pending):
                return False
        elif (core_node := cls in _NODES) or (sql_only and _orm_contrib.node(value, pending)):
            if core_node and not _standard_sql(cls, seen):
                return False
            if cls in (expressions.OrderBy, expressions.F) and not _ORDER_HOOKS.unchanged():
                return False
            data = vars(value)
            if type(data) is not dict or not _SQL_HOOKS.isdisjoint(data):
                return False
            if core_node and cls in _FUNCTIONS and not _orm_functions.ordinary_instance(cls, data):
                return False
            if cls in (expressions.Window, expressions.OrderBy, expressions.RowRange, expressions.ValueRange) and (
                "template" in data or "frame_type" in data
            ):
                return False
            if cls is expressions.Func and (
                "arg_joiner" in data
                or "function" in data
                or "template" in data
                or type(separator := vars(cls).get("arg_joiner")) is not str
                or separator != ", "
                or vars(cls).get("function") is not None
                or type(template := vars(cls).get("template")) is not str
                or template != "%(function)s(%(expressions)s)"
            ):
                return False
            if cls is Join and sql_only:
                _join_parts(data, pending)
                continue
            if cls is ExtraWhere:
                sqls = data.get("sqls")
                if type(sqls) not in (list, tuple) or any(type(sql) is not str for sql in sqls):
                    return False
            # Django resolves F references in ORDER BY at compile time.
            # A path can contain an application transform.
            if cls in _REFERENCES:
                # An unresolved F/OuterRef can still resolve a hidden alias
                # during compilation. Restore the full walk in that case.
                if outer_select is not None:
                    pending.append(outer_select.annotations)
                    outer_select = None
                name = data.get("name")
                if type(name) is str and "__" in name and (_order_refs is None or _order_refs.get(key) != name):
                    return False
            for name, item in data.items():
                if name == "convert_value":
                    if not _django_converter(item):
                        return False
                elif name == "lhs" and not core_node and _prepared_array_lhs(cls, data, pending, seen):
                    continue
                elif (
                    name == "base_field"
                    and not core_node
                    and cls.__name__ == "IndexTransform"
                    and type(item) is type
                    and item in _GENERATED_OUTPUTS
                ):
                    # A manually constructed index expression can carry the
                    # field class itself as metadata under an explicit cast.
                    continue
                elif (
                    name == "rhs"
                    and sql_only
                    and cls in _RELATED_TUPLES
                    and type(lhs := data.get("lhs")) is expressions.ColPairs
                ):
                    from ._orm_relations import loaded_tuple_keys  # noqa: PLC0415

                    keys = loaded_tuple_keys(lhs, item, many=cls is related_lookups.RelatedIn)
                    pending.append(item if keys is None else keys)
                elif (
                    cls is expressions.Col
                    and name == "output_field"
                    and sql_only
                    and item is not data.get("target")
                    and generic_join(item) is not None
                ):
                    # RelatedIsNull keeps the relation as the output type of
                    # a Col whose actual target is the joined model's PK.
                    continue
                elif name == "bilateral_transforms" and sql_only and type(item) is list and item:
                    if not _orm_contrib.unaccent_chain(item):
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
        elif (sql_only or database is not None) and _orm_ranges.is_range(cls):
            if not _orm_ranges.endpoints(value, pending):
                return False
        elif sql_only:
            if not _field(value, sql_only=True) and not (worker_field is not None and worker_field(value)):
                return False
        else:
            return False
    return True


def has_empty_predicate(query) -> bool:
    """Hint that compilation may finish without a connection. The compiler decides."""
    if type(query) is models.QuerySet:
        query = vars(query).get("_query")
    if type(query) is AggregateQuery:
        query = vars(query).get("inner_query")
    return (
        type(query) is Query
        and type(where := vars(query).get("where")) is WhereNode
        and type(children := vars(where).get("children")) is list
        and any(type(child) is NothingNode for child in children)
    )


def can_compile_query(query: Query, *, sql_only=False, leased=False, worker_keys=False, worker_field=None) -> bool:
    """Inspect a resolved query without invoking its methods."""
    return (
        type(type(query)) is type
        and type(query) in _COMPILERS
        and safe_value(query, sql_only=sql_only, leased=leased, worker_keys=worker_keys, worker_field=worker_field)
    )


def can_compile(compiler: Any, *, leased=False, worker_keys=False, worker_field=None) -> bool:
    """Django compilers only. A custom compiler can change execution semantics."""
    cls = type(compiler)
    if type(cls) is not type or cls not in _COMPILER_CLASSES:
        return False
    data = vars(compiler)
    if type(data) is not dict or not _COMPILER_HOOKS.isdisjoint(data):
        return False
    query = compiler.query
    # Only the SQL moves to the loop here. Direct calls must also check row construction.
    return (
        can_compile_query(query, sql_only=True, leased=leased, worker_keys=worker_keys, worker_field=worker_field)
        and _COMPILERS[type(query)] is cls
        and ((returning := data.get("returning_fields")) is None or safe_value(returning, sql_only=True))
    )


def dispatch_checks(compiler, *, local=False) -> _DispatchChecks | None:
    """Keep locks with their owner. Check mutable file paths again after the loop obtains a connection."""
    checks = _DispatchChecks(local)
    return checks if can_compile(compiler, leased=True if local else checks) else None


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
        # Django has already serialized the geometry. Avoid importing GIS
        # on installations without GEOS and keep custom adapters on threads.
        adapter = sys.modules.get("django.contrib.gis.db.backends.postgis.adapter")
        if adapter is not None and cls is getattr(adapter, "PostGISAdapter", None):
            if type(value.ewkb) is bytes and type(value.is_geometry) is bool and type(value.geography) is bool:
                continue
            return False
        if not safe_value(value, database=database):
            return False
    return True
