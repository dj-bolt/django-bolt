"""Build a single-use plan for a filtered model read.

The terminal clone already has its final predicates, order and limits.
Its lookup objects can still be shared with a caller. Read the current
operands and discard the plan after compiling it. On a miss, Django still
creates the compiler used for resolved SQL and row metadata.
"""

import sys

from django.db.models import ForeignKey, ForeignObject, OneToOneField, Q
from django.db.models.expressions import Col
from django.db.models.options import Options
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_native, _orm_postgres, _orm_resolved, _orm_root, _orm_schema
from ._orm_eligibility import _COMPILERS, _LOOKUP_MEMBERS, _ORDER_HOOKS, _SQL
from ._orm_hooks import constants, django_hooks, original
from ._orm_rows import native_supported

_COMPILER = _COMPILERS[Query]
_LOOKUP = _LOOKUP_MEMBERS | {"_constructor_args"}
_HOOKS = _core._OrmGuard(
    (
        *django_hooks((_COMPILER,), ("collapse_group_by",)).values(),
        *(
            constants(vars(owner), ("query", "connection", "quote_cache", "select", "elide_empty"))
            for owner in _COMPILER.__mro__[:-1]
        ),
        *django_hooks((Col, PositionRef), ("__init__", "__eq__", "__setattr__")).values(),
        constants(
            vars(ForeignObject),
            foreign_related_fields=original(ForeignObject, "foreign_related_fields", cached_property),
        ),
        *(constants(vars(owner), ("foreign_related_fields",)) for owner in (ForeignKey, OneToOneField)),
        constants(
            vars(Options),
            ("db_table", "model", "ordering", "local_fields", "pk"),
            label=original(Options, "label", property),
            concrete_fields=original(Options, "concrete_fields", cached_property),
        ),
    )
)


def _ordered_column(col, table, field):
    # ORDER BY hashes all selected columns. Check cached identities without calling user code.
    values = col.__dict__
    args = values.get("_constructor_args")
    if type(args) is not tuple or len(args) != 2:
        return False
    positional, keywords = args
    if (
        type(positional) is not tuple
        or len(positional) != 2
        or positional[0] is not table
        or positional[1] is not field
        or type(keywords) is not dict
        or keywords
    ):
        return False
    if "identity" not in values:
        return True
    key = values["identity"]
    if type(key) is not tuple or len(key) != 4 or key[0] is not Col:
        return False
    for part in key[1:]:
        if type(part) is not tuple or len(part) != 2 or type(part[0]) is not str:
            return False
    target = key[2][1]
    return (
        key[1][1] is table
        and type(target) is tuple
        and len(target) == 2
        and type(target[0]) is str
        and type(target[1]) is str
        and key[3][1] is None
    )


def _local_table(data, table):
    # Foreign-key predicates may leave trimmed joins. Only the base
    # table can contribute SQL, including during ORDER BY resolution.
    aliases, refs, tables = data["alias_map"], data["alias_refcount"], data["table_map"]
    if (
        not len(aliases) == len(refs) == len(tables)
        or next(iter(aliases), None) is not table
        or data.get("base_table", table) is not table
        or type(path := data.get("_lookup_joins")) is not list
        or next(iter(path), None) is not table
    ):
        return False
    for mapping in (refs, tables, aliases):
        for key in mapping:
            if type(key) is not str:
                return False
    for key in data["used_aliases"]:
        if key is not table:
            return False
    for key in path:
        if type(key) is not str or key not in aliases:
            return False
    for key, entry in aliases.items():
        if (
            type(count := refs.get(key)) is not int
            or type(names := tables.get(key)) is not list
            or len(names) != 1
            or next(iter(names), None) is not key
        ):
            return False
        if key is table:
            if (
                type(entry) is not BaseTable
                or count <= 0
                or type(attrs := vars(entry)) is not dict
                or len(attrs) != 2
                or attrs.get("table_name") is not table
                or attrs.get("table_alias") is not table
            ):
                return False
        elif type(entry) is not Join or count:
            return False
    return True


def _ordered_columns(schema):
    for field, _, _, _ in schema._fields:
        col = field.__dict__.get("cached_col")
        if col is not None and not _ordered_column(col, schema._table, field):
            return False
    return True


def _filter_plan(schema, children):
    # One builder call for the entire AND. Positional pairs retain order
    # and allow several tests of the same field and operator.
    predicates = []
    for child in tuple(children):
        cls = type(child)
        if type(cls) is not type or (comparison := _orm_schema.TERMINAL_COMPARISONS.get(cls)) is None:
            return None
        op, guard = comparison
        if guard is None or not guard.unchanged():
            return None
        values = vars(child)
        if type(values) is not dict or len(values) > len(_LOOKUP):
            return None
        for key in values:
            if type(key) is not str or key not in _LOOKUP:
                return None
        if (
            type(transforms := values.get("bilateral_transforms")) is not list
            or transforms
            or values.get("contains_aggregate", False) is not False
            or values.get("contains_over_clause", False) is not False
            or type(lhs := values.get("lhs")) is not Col
            or type(col := vars(lhs)) is not dict
            or col.get("alias") is not schema._table
            or col.get("contains_aggregate", False) is not False
            or col.get("contains_over_clause", False) is not False
            or (i := schema._positions.get(id(col.get("target")))) is None
            or (type(rhs := values.get("rhs")) is not int and type(rhs) is not str)
        ):
            return None
        field, _, column, allowed = schema._fields[i]
        if (
            allowed.get(op) is not cls
            or col.get("output_field") is not field
            or (attrs := vars(field)).get("cached_col") is not lhs
        ):
            return None
        if (relation := schema._targets.get(i)) is not None:
            targets = attrs.get("foreign_related_fields")
            if type(targets) is not tuple or len(targets) != 1 or targets[0] is not relation[1]:
                return None
        predicates.append((column[1] + "__" + op, rhs))
    return schema.plan.filter(Q, tuple(predicates), {}, False)


def compile_private(qs, wrapper):
    """Compile only a private clone that uses the ordinary SQLCompiler."""
    if (
        not _orm_native.plain_read(qs)
        or qs._for_write
        or (data := _orm_root.read_state(qs._query, qs.model, filtered=True)) is None
        or not _orm_resolved.enabled()
        or not _HOOKS.unchanged()
        or not _orm_root.standard_filter()
        or not _SQL[Col].unchanged()
        or not _SQL[WhereNode].unchanged()
        or type(low := data.get("low_mark", 0)) is not int
        or type(high := data.get("high_mark")) is not int
        or not 0 <= low < high <= sys.maxsize
        or type(order := data.get("order_by", ())) is not tuple
        or type(extra := data.get("extra_order_by", ())) is not tuple
        or extra
        or type(default := data.get("default_ordering", True)) is not bool
        or type(standard := data.get("standard_ordering", True)) is not bool
        or not (children := vars(data["where"])["children"])
        or (schema := _orm_schema.schema_for(qs.model)) is None
        or not schema.names
        or schema.conversions
        or not _local_table(data, schema._table)
        or not schema.resolves_fields()
        # Django has already resolved each lookup. Check the live classes
        # below, even if a newer registration would now choose another one.
        or not schema.accepts(())
    ):
        return None
    if not order and default:
        order = schema._ordering
    if order and not _ordered_columns(schema):
        return None
    if (plan := _filter_plan(schema, children)) is None:
        return None
    if order or schema._ordering:
        for key in order:
            if type(key) is not str:
                return None
        if not _ORDER_HOOKS.unchanged() or (plan := plan.order_by(order)) is None:
            return None
        if not standard and (plan := plan.reverse()) is None:
            return None
    if (plan := plan.slice(low, high)) is None:
        return None
    adapters = _orm_postgres.integer_adapters(wrapper, plan.lookups())
    if adapters is None or not native_supported(qs, schema.names):
        return None
    statement = plan.compile("all", adapters)
    return (*statement, schema.names) if statement is not None else None
