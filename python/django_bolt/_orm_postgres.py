"""Validate PostgreSQL backend features and parameter adapters before compiling."""

from __future__ import annotations

import sys
from functools import lru_cache
from types import FunctionType, ModuleType

import django
from django.db.backends.postgresql import compiler as pg

from . import _core
from ._orm_hooks import constants, django_hooks

_OPERATORS = {
    "exact": "= %s",
    "gt": "> %s",
    "gte": ">= %s",
    "lt": "< %s",
    "lte": "<= %s",
    "iexact": "= UPPER(%s)",
    "contains": "LIKE %s",
    "startswith": "LIKE %s",
    "endswith": "LIKE %s",
    "icontains": "LIKE UPPER(%s)",
    "istartswith": "LIKE UPPER(%s)",
    "iendswith": "LIKE UPPER(%s)",
}
_OPERATIONS = frozenset(
    {
        "compiler",
        "check_expression_support",
        "quote_name",
        "lookup_cast",
        "field_cast_sql",
        "limit_offset_sql",
        "no_limit_value",
        "prep_for_like_query",
        "prep_for_iexact_query",
        "get_db_converters",
        "adapt_datefield_value",
        "adapt_datetimefield_value",
        "adapt_timefield_value",
        "adapt_durationfield_value",
        "adapt_decimalfield_value",
        "adapt_integerfield_value",
        "integer_field_range",
        "max_in_list_size",
        "conditional_expression_supported_in_where_clause",
    }
)
_OPS_OVERRIDES = _OPERATIONS | {"compiler_module", "integerfield_type_map", "integer_field_ranges"}
_FEATURES = {
    "interprets_empty_strings_as_nulls": False,
    "supports_boolean_expr_in_select_clause": True,
    "supports_order_by_nulls_modifier": True,
}
if django.VERSION >= (6, 1):
    _FEATURES["pattern_lookup_needs_param_pattern"] = True
_PG_FEATURES = {"has_native_duration_field": True, "has_native_uuid_field": True}
_FEATURE_OVERRIDES = frozenset(_FEATURES) | frozenset(_PG_FEATURES)


@lru_cache(maxsize=1)
def _backend(cls):
    """Inspect the loaded backend. Other projects need no PostgreSQL driver."""
    module = sys.modules.get("django.db.backends.postgresql.base")
    if type(module) is not ModuleType or vars(module).get("DatabaseWrapper") is not cls:
        return None
    ops = vars(module)["DatabaseOperations"]
    features = vars(module)["DatabaseFeatures"]
    database = vars(cls).get("Database")
    if (
        type(ops) is not type
        or type(features) is not type
        or type(database) is not ModuleType
        or database is not sys.modules.get("psycopg")
        or type(types := vars(database).get("types")) is not ModuleType
        or type(numeric := vars(types).get("numeric")) is not ModuleType
        or type(operators := vars(cls).get("operators")) is not dict
        or type(mapping := vars(ops).get("integerfield_type_map")) is not dict
        or type(ranges := vars(ops.__base__).get("integer_field_ranges")) is not dict
        or type(compiler := vars(ops).get("compiler_module")) is not str
        or compiler != pg.__name__
        or type(vendor := vars(cls).get("vendor")) is not str
        or vendor != "postgresql"
    ):
        return None
    adapters = {name: vars(numeric).get(name) for name in ("Int2", "Int4", "Int8")}
    expected = {}
    bounds = {}
    constructors = []
    for prefix, bits, adapter in zip(("Small", "", "Big"), (15, 31, 63), adapters.values(), strict=True):
        if type(adapter) is not type or adapter.__base__ is not int:
            return None
        # Rust invokes these constructors when it binds a typed parameter.
        new = vars(adapter).get("__new__")
        if type(new) is not staticmethod or type(new.__func__) is not FunctionType:
            return None
        owner = new.__func__.__globals__.get("__name__")
        if type(owner) is not str or not owner.startswith("psycopg."):
            return None
        constructors.append(constants(vars(adapter), ("__init__",), __new__=new))
        field = prefix + "IntegerField"
        expected[field] = expected["Positive" + field] = adapter
        for name in (field, "Positive" + field, prefix + "AutoField"):
            pair = ranges.get(name)
            if (
                type(pair) is not tuple
                or len(pair) != 2
                or type(pair[0]) is not int
                or type(pair[1]) is not int
                or pair != (0 if name.startswith("Positive") else -(1 << bits), (1 << bits) - 1)
            ):
                return None
            bounds[name] = pair

    guard = _core._OrmGuard(
        (
            *django_hooks((ops,), _OPERATIONS).values(),
            *django_hooks((cls, ops, features), ("__getattribute__",)).values(),
            constants(vars(cls), ("ops", "features"), Database=database, operators=operators, vendor=vendor),
            constants(vars(ops), ("integer_field_ranges",), compiler_module=compiler, integerfield_type_map=mapping),
            constants(vars(ops.__base__), integer_field_ranges=ranges),
            constants(vars(features), _FEATURES, **_PG_FEATURES),
            constants(vars(features.__base__), **_FEATURES),
            constants(vars(database), types=types),
            constants(vars(types), numeric=numeric),
            constants(vars(numeric), **adapters),
            constants(mapping, **expected),
            constants(ranges, **bounds),
            *constructors,
        )
    )
    return guard, ops, features, operators, tuple(adapters.values())


def integer_adapters(wrapper, lookups: tuple[tuple[int, str], ...]) -> tuple | None:
    """Check the active wrapper and return psycopg's signed integer types."""
    cls = type(wrapper)
    if type(cls) is not type or (backend := _backend(cls)) is None:
        return None
    guard, operations, features, operators, adapters = backend
    if not guard.unchanged():
        return None
    data = vars(wrapper)
    if (
        "operators" in data
        or "Database" in data
        or "vendor" in data
        or type(ops := data.get("ops")) is not operations
        or type(flags := data.get("features")) is not features
        or not _OPS_OVERRIDES.isdisjoint(state := vars(ops))
        or not _FEATURE_OVERRIDES.isdisjoint(vars(flags))
        or ((cache := state.get("_cache")) is not None and cache is not pg)
    ):
        return None
    for _, name in lookups:
        if (expected := _OPERATORS.get(name)) is not None:
            actual = operators.get(name)
            if type(actual) is not str or actual != expected:
                return None
    return adapters


def clear() -> None:
    _backend.cache_clear()
