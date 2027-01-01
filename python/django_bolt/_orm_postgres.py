"""Validate PostgreSQL backend features and parameter adapters before compiling."""

from __future__ import annotations

import sys
from functools import lru_cache
from types import FunctionType, ModuleType

import django
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections
from django.db import connection as default_connection
from django.db.backends.postgresql import compiler as pg
from django.db.models.sql import query as sql_query
from django.utils import connection as connection_module

from . import _core, _orm_temporal
from ._orm_eligibility import _COLUMN_TYPE_HOOKS, number_owner
from ._orm_hooks import CLASS_METADATA, check_cached, constants, django_hooks, original

# DatabaseOperations.compiler() imports this module lazily. Check its
# live binding before skipping compiler construction for reads or writes.
COMPILER_MODULE = (
    constants(vars(sys), modules=sys.modules),
    constants(sys.modules, **{pg.__name__: pg}),
    constants(vars(sql_query), connections=connections),
)
SELECT_COMPILERS = (
    *COMPILER_MODULE,
    constants(vars(pg), SQLCompiler=pg.SQLCompiler, SQLAggregateCompiler=pg.SQLAggregateCompiler),
)

_PROXY = connection_module.ConnectionProxy
_PROXY_KEYS = CLASS_METADATA | {
    "__init__",
    "__getattr__",
    "__setattr__",
    "__delattr__",
    "__contains__",
    "__eq__",
    "__hash__",
    "__dict__",
    "__weakref__",
}
_proxy_getattr = vars(_PROXY).get("__getattr__")


def default_backend():
    """Validate django.db.connection without replacing the compiler's public proxy."""
    # A proxy follows the local wrapper on each attribute access. Consult
    # only the default singleton and never transport it between threads.
    if (
        type(default_connection) is not _PROXY
        or type(_proxy_getattr) is not FunctionType
        or _proxy_getattr.__globals__ is not vars(connection_module)
        or _proxy_getattr.__qualname__ != "ConnectionProxy.__getattr__"
        or vars(_PROXY).get("__getattr__") is not _proxy_getattr
        or not _PROXY_KEYS.issuperset(vars(_PROXY))
    ):
        return None
    state = vars(default_connection)
    if (
        type(state) is not dict
        or len(state) != 2
        or state.get("_alias") is not DEFAULT_DB_ALIAS
        or state.get("_connections") is not connections
    ):
        return None
    return connections[DEFAULT_DB_ALIAS]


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
    "regex": "~ %s",
    "iregex": "~* %s",
}
_OPERATIONS = frozenset(
    {
        "compiler",
        "distinct_sql",
        "check_expression_support",
        "quote_name",
        "lookup_cast",
        "date_extract_sql",
        "time_extract_sql",
        "datetime_extract_sql",
        "datetime_cast_date_sql",
        "datetime_cast_time_sql",
        "_convert_sql_to_tz",
        "_prepare_tzname_delta",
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
        "adapt_ipaddressfield_value",
        "year_lookup_bounds_for_date_field",
        "year_lookup_bounds_for_datetime_field",
        "integer_field_range",
        "max_in_list_size",
        "conditional_expression_supported_in_where_clause",
        "combine_expression",
    }
)
_OPS_OVERRIDES = _OPERATIONS | {"compiler_module", "integerfield_type_map", "integer_field_ranges"}
_WORKER_OPS_OVERRIDES = _OPS_OVERRIDES - {"max_in_list_size"}
_FEATURES = {
    "interprets_empty_strings_as_nulls": False,
    "supports_boolean_expr_in_select_clause": True,
    "supports_order_by_nulls_modifier": True,
    "supports_logical_xor": False,
}
if django.VERSION >= (6, 1):
    _FEATURES["pattern_lookup_needs_param_pattern"] = True
_PG_FEATURES = {"has_native_duration_field": True, "has_native_uuid_field": True}
_FEATURE_OVERRIDES = frozenset(_FEATURES) | frozenset(_PG_FEATURES)


READ_ENGINES = ("django.db.backends.postgresql", "django.contrib.gis.db.backends.postgis")
_POSTGIS = "django.contrib.gis.db.backends.postgis.base"


def _spatial_classes(cls, postgres, ops, features):
    """Check the exact Django PostGIS classes without importing optional GIS libraries."""
    module = sys.modules.get(_POSTGIS)
    if type(module) is not ModuleType or cls is not vars(module).get("DatabaseWrapper"):
        return None
    geo_ops = vars(module).get("PostGISOperations")
    geo_features = vars(module).get("DatabaseFeatures")
    spatial = sys.modules.get("django.contrib.gis.db.backends.base.operations")
    flags = sys.modules.get("django.contrib.gis.db.backends.base.features")
    if (
        type(geo_ops) is not type
        or type(geo_features) is not type
        or type(spatial) is not ModuleType
        or type(flags) is not ModuleType
        or cls.__bases__ != (postgres,)
        or geo_ops.__bases__ != (spatial.BaseSpatialOperations, ops)
        or geo_features.__bases__ != (flags.BaseSpatialFeatures, features)
    ):
        return None
    # These methods add spatial checks and converters. Native plans must
    # still reject geometry fields and spatial expressions.
    methods = {}
    for name in ("check_expression_support", "get_db_converters"):
        method = vars(spatial.BaseSpatialOperations).get(name)
        if (
            type(method) is not FunctionType
            or method.__globals__ is not vars(spatial)
            or method.__qualname__ != f"BaseSpatialOperations.{name}"
        ):
            return None
        methods[name] = method
    ops_keys = _OPS_OVERRIDES | {"__getattribute__", "prepare_join_on_clause"}
    feature_keys = _FEATURE_OVERRIDES | {"__getattribute__"}
    checks = (
        constants(
            cls,
            ("__getattribute__", "ops", "features", "Database", "vendor", "operators", "pattern_esc", "pattern_ops"),
        ),
        constants(geo_ops, ops_keys | {"disallowed_aggregates"}),
        constants(spatial.BaseSpatialOperations, ops_keys - methods.keys(), disallowed_aggregates=(), **methods),
        constants(geo_features, feature_keys),
        constants(flags.BaseSpatialFeatures, feature_keys),
    )
    return geo_ops, geo_features, checks


_validated_backend = None


def _backend(cls):
    """Inspect the loaded backend. Other projects need no PostgreSQL driver."""
    global _validated_backend
    cached = _validated_backend
    if cached is not None and cached[0] is cls:
        return cached[1]
    module = sys.modules.get("django.db.backends.postgresql.base")
    if type(module) is not ModuleType or type(postgres := vars(module).get("DatabaseWrapper")) is not type:
        return None
    ops = vars(module)["DatabaseOperations"]
    features = vars(module)["DatabaseFeatures"]
    checks = ()
    concrete_ops, concrete_features = ops, features
    if cls is not postgres:
        spatial = _spatial_classes(cls, postgres, ops, features)
        if spatial is None:
            return None
        concrete_ops, concrete_features, checks = spatial
    database = vars(postgres).get("Database")
    if (
        type(ops) is not type
        or type(features) is not type
        or type(database) is not ModuleType
        or database is not sys.modules.get("psycopg")
        or type(types := vars(database).get("types")) is not ModuleType
        or type(numeric := vars(types).get("numeric")) is not ModuleType
        or type(operators := vars(postgres).get("operators")) is not dict
        or type(mapping := vars(ops).get("integerfield_type_map")) is not dict
        or type(ranges := vars(ops.__base__).get("integer_field_ranges")) is not dict
        or type(compiler := vars(ops).get("compiler_module")) is not str
        or compiler != pg.__name__
        or type(vendor := vars(postgres).get("vendor")) is not str
        or vendor != "postgresql"
    ):
        return None
    adapters = {name: vars(numeric).get(name) for name in ("Int2", "Int4", "Int8")}
    expected = {}
    bounds = {}
    constructors = []
    for prefix, bits, adapter in zip(("Small", "", "Big"), (15, 31, 63), adapters.values(), strict=True):
        if type(adapter) is not type or (owner := number_owner(adapter, int)) is None:
            return None
        # Rust invokes these constructors when it binds a typed parameter.
        if owner is not adapter:
            constructors.append(constants(adapter, ("__init__", "__new__")))
        new = vars(owner).get("__new__")
        if type(new) is not staticmethod or type(new.__func__) is not FunctionType:
            return None
        wrappers = sys.modules.get("psycopg._wrappers")
        if (
            type(wrappers) is not ModuleType
            or new.__func__.__globals__ is not vars(wrappers)
            or new.__func__.__qualname__ != f"{owner.__name__}.__new__"
        ):
            return None
        constructors.append(constants(owner, ("__init__",), __new__=new))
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
            *checks,
            *django_hooks((postgres, ops, features), ("__getattribute__",)).values(),
            constants(postgres, ("ops", "features"), Database=database, operators=operators, vendor=vendor),
            constants(ops, ("integer_field_ranges",), compiler_module=compiler, integerfield_type_map=mapping),
            constants(ops.__base__, integer_field_ranges=ranges),
            constants(features, _FEATURES, **_PG_FEATURES),
            constants(features.__base__, **_FEATURES),
            constants(vars(database), types=types),
            constants(vars(types), numeric=numeric),
            constants(vars(numeric), **adapters),
            constants(mapping, **expected),
            constants(ranges, **bounds),
            *constructors,
        )
    )
    # An override at first use cannot establish the reference state. Once
    # Django's methods are restored, a later call can build a valid guard.
    if not guard.unchanged():
        return None
    backend = guard, concrete_ops, concrete_features, operators, tuple(adapters.values()), cls is not postgres
    _validated_backend = cls, backend
    return backend


def integer_adapters(wrapper, lookups: tuple[tuple[int, str], ...], *, worker_in=False, read=False) -> tuple | None:
    """Return psycopg integer types, a session-local zone for temporal extracts, and the bounds of a year."""
    cls = type(wrapper)
    if type(cls) is not type or (backend := _backend(cls)) is None:
        return None
    guard, operations, features, operators, adapters, spatial = backend
    if not guard.unchanged():
        return None
    if spatial and not read:
        return None
    data = vars(wrapper)
    overrides = _WORKER_OPS_OVERRIDES if worker_in else _OPS_OVERRIDES
    if (
        "operators" in data
        or "Database" in data
        or "vendor" in data
        or type(ops := data.get("ops")) is not operations
        or type(flags := data.get("features")) is not features
        or not overrides.isdisjoint(state := vars(ops))
        or "disallowed_aggregates" in state
        or not _FEATURE_OVERRIDES.isdisjoint(vars(flags))
        or ((cache := state.get("_cache")) is not None and cache is not pg)
    ):
        return None
    temporal = years = False
    for _, name in lookups:
        if (expected := _OPERATORS.get(name)) is not None:
            actual = operators.get(name)
            if type(actual) is not str or actual != expected:
                return None
        elif name in _orm_temporal.TRANSFORMS:
            temporal = True
            years = years or name in _orm_temporal.YEARS
    zone = None
    if temporal and settings.USE_TZ:
        zone = _orm_temporal.timezone_name()
        if zone is None:
            return None
        # PostgreSQL reverses the sign of fixed offsets. The same statement
        # can be compiled under several timezone.override() contexts.
        zone = ops._prepare_tzname_delta(zone)
    if years:
        if zone is not None and not _orm_temporal.standard_moments():
            return None
        return *adapters, zone, ops.year_lookup_bounds_for_datetime_field, ops.year_lookup_bounds_for_date_field
    return adapters if zone is None else (*adapters, zone)


@lru_cache(maxsize=1)
def _join_guard(operations):
    # PostgreSQL delegates to the base implementation before choosing a cast.
    return _core._OrmGuard(
        (
            *_COLUMN_TYPE_HOOKS,
            constants(operations, prepare_join_on_clause=original(operations, "prepare_join_on_clause")),
            constants(
                operations.__base__, prepare_join_on_clause=original(operations.__base__, "prepare_join_on_clause")
            ),
        )
    )


def supports_joins(wrapper) -> bool:
    """The native join graph emits column equality without calling the backend."""
    # integer_adapters() already validated the wrapper and operations types.
    ops = vars(wrapper)["ops"]
    operations = type(ops)
    if len(operations.__bases__) == 2:
        # The PostGIS guard checks both classes before PostgreSQL in the MRO.
        operations = operations.__bases__[1]
    return "prepare_join_on_clause" not in vars(ops) and check_cached(_join_guard, operations)


_SET_FEATURES = (
    "supports_select_union",
    "supports_select_intersection",
    "supports_select_difference",
    "supports_slicing_ordering_in_compound",
    "supports_parentheses_in_compound",
)
_SET_OPERATORS = {"union": "UNION", "intersection": "INTERSECT", "difference": "EXCEPT"}


def supports_combinations(wrapper) -> bool:
    """Inspect the validated PostgreSQL classes without binding custom descriptors."""
    # integer_adapters() already checked the wrapper, operations and features
    # types. Check class and instance overrides before either compiler runs.
    features = wrapper.features
    local, postgres, base = vars(features), vars(type(features)), vars(type(features).__base__)
    for name in _SET_FEATURES:
        if local.get(name, True) is not True or postgres.get(name, base.get(name)) is not True:
            return False
    ops = wrapper.ops
    standard = vars(type(ops)).get("set_operators", vars(type(ops).__base__).get("set_operators"))
    if type(standard) is not dict:
        return False
    operators = vars(ops).get("set_operators", standard)
    return (
        type(operators) is dict
        and len(operators) == len(_SET_OPERATORS)
        and all(
            type(name) is str and type(value) is str and _SET_OPERATORS.get(name) == value
            for name, value in operators.items()
        )
    )


def clear() -> None:
    global _validated_backend
    _validated_backend = None
