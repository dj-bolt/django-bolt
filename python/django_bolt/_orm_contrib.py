"""Recognize optional Django PostgreSQL classes without importing them.

Importing contrib.postgres can install additional lookups on core fields.
Only inspect classes from modules Django or the application already loaded.
"""

from __future__ import annotations

import sys
from types import FunctionType, GetSetDescriptorType, ModuleType, NoneType

from django.db import models
from django.utils.functional import cached_property

from . import _core
from ._orm_hooks import constants, django_hooks, stock

_PREFIX = "django.contrib.postgres."
_GUARDS = {}
_SQL = frozenset(("function", "template", "arg_joiner", "postgres_operator", "lookup_name", "filter_template"))
_PROPERTIES = frozenset(
    (
        "output_field",
        "convert_value",
        "lhs",
        "conditional",
        "_output_field_or_none",
        "contains_aggregate",
        "contains_over_clause",
        "contains_column_references",
        "contains_subquery",
    )
)


def _original(base, name, method):
    if name == "__dict__":
        return type(method) is GetSetDescriptorType
    if name in _SQL:
        return type(method) in (str, NoneType)
    if name in _PROPERTIES:
        if name == "output_field" and type(type(method)) is type and issubclass(type(method), models.Field):
            return True  # The walk checks the actual field on each query.
        if name == "contains_aggregate" and type(method) is bool:
            return True
        if type(method) is cached_property:
            return stock(name, method.func)
        if type(method) is property:
            method = method.fget
            if stock(name, method):
                return True
    module = vars(base).get("__module__")
    if type(module) is not str or not module.startswith(_PREFIX):
        return False
    source = sys.modules.get(module)
    return (
        type(source) is ModuleType
        and type(method) is FunctionType
        and method.__globals__ is vars(source)
        and method.__qualname__ == f"{base.__qualname__}.{name}"
    )


def standard(cls, module, names, hooks):
    """Require an exact exported class and unchanged methods throughout its MRO."""
    if type(cls) is not type or type(cls.__name__) is not str or cls.__name__ not in names:
        return False
    path = _PREFIX + module
    source = sys.modules.get(path)
    if (
        type(source) is not ModuleType
        or vars(source).get(cls.__name__) is not cls
        or type(cls.__module__) is not str
        or cls.__module__ != path
    ):
        return False
    key = (cls, hooks)
    guard = _GUARDS.get(key)
    if guard is None:
        checks = django_hooks((cls,), (*hooks, "__dict__"))
        properties = []
        for base, (attrs, absent, present) in checks.items():
            for name in absent.intersection(attrs):
                item = attrs[name]
                if not _original(base, name, item):
                    return False
                if type(item) is cached_property:
                    properties.append(constants(vars(item), func=item.func))
                present += ((name, item),)
                absent = absent.difference((name,))
            checks[base] = attrs, absent, present
        _GUARDS[key] = guard = _core._OrmGuard((*checks.values(), *properties))
    return guard.unchanged()


_NODES = {
    "aggregates.general": ("BitAnd", "BitOr", "BitXor", "BoolAnd", "BoolOr", "JSONBAgg"),
    "aggregates.statistics": (
        "Corr",
        "CovarPop",
        "RegrAvgX",
        "RegrAvgY",
        "RegrCount",
        "RegrIntercept",
        "RegrR2",
        "RegrSlope",
        "RegrSXX",
        "RegrSXY",
        "RegrSYY",
    ),
    "fields.array": (
        "ArrayExact",
        "ArrayContains",
        "ArrayContainedBy",
        "ArrayOverlap",
        "ArrayInLookup",
        "ArrayLenTransform",
        "IndexTransform",
        "SliceTransform",
    ),
    "fields.hstore": ("KeyTransform", "KeysTransform", "ValuesTransform"),
    "lookups": (
        "DataContains",
        "ContainedBy",
        "HasKey",
        "HasKeys",
        "HasAnyKeys",
        "TrigramSimilar",
        "TrigramWordSimilar",
        "TrigramStrictWordSimilar",
    ),
    "search": (
        "TrigramSimilarity",
        "TrigramDistance",
        "TrigramWordSimilarity",
        "TrigramWordDistance",
        "TrigramStrictWordSimilarity",
        "TrigramStrictWordDistance",
    ),
}
_METHODS = frozenset(
    (
        "__getattribute__",
        "__getattr__",
        "as_sql",
        "as_postgresql",
        "process_lhs",
        "process_rhs",
        "batch_process_rhs",
        "rhs_is_direct_value",
        "apply_bilateral_transforms",
        "get_prep_lookup",
        "get_db_prep_lookup",
        "get_source_expressions",
        "set_source_expressions",
        "resolve_expression",
        "_resolve_output_field",
        "get_group_by_cols",
        "get_db_converters",
        "select_format",
    )
)


# A data descriptor can replace even a stored attribute on a stock class.
_NODE_HOOKS = (
    _METHODS
    | _SQL
    | _PROPERTIES
    | {
        "rhs",
        "bilateral_transforms",
        "source_expressions",
        "extra",
        "distinct",
        "filter",
        "order_by",
        "base_field",
        "key_name",
        "index",
        "start",
        "end",
    }
)
_INSTANCE_HOOKS = _METHODS | (_SQL - {"function"})


def node(value, pending):
    """Check a resolved node before the regular expression walk inspects its arguments."""
    cls = type(value)
    module = vars(cls).get("__module__")
    if type(module) is not str or not module.startswith(_PREFIX):
        return False
    module = module[len(_PREFIX) :]
    names = _NODES.get(module)
    if names is None or not standard(cls, module, names, _NODE_HOOKS):
        return False
    data = vars(value)
    if type(data) is not dict or not _INSTANCE_HOOKS.isdisjoint(data):
        return False
    if "function" in data and (
        cls.__name__ != "CovarPop"
        or type(data["function"]) is not str
        or data["function"] not in ("COVAR_POP", "COVAR_SAMP")
    ):
        return False
    if "extra" in data and (type(data["extra"]) is not dict or data["extra"]):
        return False
    # Some aggregates and transforms store their output field on the class,
    # outside vars(value). Never evaluate a property to discover the field.
    for base in cls.__mro__:
        if "output_field" not in (attrs := vars(base)):
            continue
        output = attrs["output_field"]
        if type(output) not in (property, cached_property):
            pending.append(output)
        return True
    return False
