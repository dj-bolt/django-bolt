"""Recognize optional Django contrib classes without importing them.

Importing contrib.postgres can install additional lookups on core fields.
Only inspect classes from modules Django or the application already loaded.
"""

from __future__ import annotations

import sys
from inspect import getattr_static
from types import FunctionType, GetSetDescriptorType, ModuleType, NoneType

from django.db import models
from django.utils import deconstruct
from django.utils.functional import cached_property

from . import _core, _orm_ranges, _orm_resolved_json, _orm_transforms
from ._orm_functions import constructor_options, literal_defaults, standard_template
from ._orm_hooks import constants, django_hooks, original, stock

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
        "db",
    )
)


def _original(base, name, method, package):
    if name == "__dict__":
        return type(method) is GetSetDescriptorType
    if name == "__new__":
        return (
            type(method) is staticmethod
            and type(method.__func__) is FunctionType
            and method.__func__.__globals__ is vars(deconstruct)
        )
    if name in _SQL:
        return type(method) in (str, NoneType)
    if name in _PROPERTIES:
        if name == "output_field" and type(type(method)) is type and issubclass(type(method), models.Field):
            return True  # The walk checks the actual field on each query.
        if name == "contains_aggregate" and type(method) is bool:
            return True
        if type(method) is cached_property:
            method = method.func
            if stock(name, method):
                return True
        elif type(method) is property:
            method = method.fget
            if stock(name, method):
                return True
    module = vars(base).get("__module__")
    if type(module) is not str or not module.startswith(package):
        return False
    source = sys.modules.get(module)
    return (
        type(source) is ModuleType
        and type(method) is FunctionType
        and method.__globals__ is vars(source)
        and method.__qualname__ == f"{base.__qualname__}.{name}"
    )


def _exported(cls, module, names, package):
    if type(cls) is not type or type(cls.__name__) is not str or cls.__name__ not in names:
        return False
    path = package + module
    source = sys.modules.get(path)
    return (
        type(source) is ModuleType
        and vars(source).get(cls.__name__) is cls
        and type(cls.__module__) is str
        and cls.__module__ == path
    )


def standard(cls, module, names, hooks, *, package=_PREFIX):
    """Require an exact exported class and unchanged methods throughout its MRO."""
    if not _exported(cls, module, names, package):
        return False
    key = (cls, hooks)
    guard = _GUARDS.get(key)
    if guard is None:
        if (issubclass(cls, models.Aggregate) or _uses_func(cls)) and not standard_template(cls):
            return False
        checks = django_hooks((cls,), (*hooks, "__dict__"))
        properties = []
        for base, (source, absent, present) in checks.items():
            attrs = vars(base) if source is base else source
            for name in absent.intersection(attrs):
                item = attrs[name]
                if not _original(base, name, item, package):
                    return False
                if type(item) is cached_property:
                    properties.append(constants(vars(item), func=item.func))
                present += ((name, item),)
                absent = absent.difference((name,))
            checks[base] = source, absent, present
        _GUARDS[key] = guard = _core._OrmGuard((*checks.values(), *properties))
    return guard.unchanged()


_NODES = {
    "expressions": ("ArraySubquery",),
    "aggregates.general": ("ArrayAgg", "BitAnd", "BitOr", "BitXor", "BoolAnd", "BoolOr", "JSONBAgg", "StringAgg"),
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
    "fields.ranges": (
        "RangeBoundary",
        "RangeContains",
        "DateTimeRangeContains",
        "RangeContainedBy",
        "FullyLessThan",
        "FullGreaterThan",
        "NotLessThan",
        "NotGreaterThan",
        "AdjacentToLookup",
        "RangeStartsWith",
        "RangeEndsWith",
        "IsEmpty",
        "LowerInclusive",
        "LowerInfinite",
        "UpperInclusive",
        "UpperInfinite",
    ),
    "functions": ("TransactionNow", "RandomUUID"),
    "lookups": (
        "Unaccent",
        "SearchLookup",
        "DataContains",
        "ContainedBy",
        "Overlap",
        "HasKey",
        "HasKeys",
        "HasAnyKeys",
        "TrigramSimilar",
        "TrigramWordSimilar",
        "TrigramStrictWordSimilar",
    ),
    "search": (
        "CombinedLexeme",
        "CombinedSearchQuery",
        "CombinedSearchVector",
        "Lexeme",
        "SearchConfig",
        "SearchHeadline",
        "SearchQuery",
        "SearchRank",
        "SearchVector",
        "SearchVectorExact",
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
        "__setattr__",
        "__copy__",
        "__getstate__",
        "__setstate__",
        "copy",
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
        "value",
        "connector",
        "config",
        "invert",
        "options",
        "prefix",
        "weight",
        "bilateral_transforms",
        "source_expressions",
        "extra",
        "distinct",
        "filter",
        "order_by",
        "base_field",
        "key_name",
        "lower",
        "upper",
        "index",
        "query",
        "start",
        "end",
    }
)
_INSTANCE_HOOKS = _METHODS | (_SQL - {"function"})
_ORDER_HOOKS = (
    "get_transform",
    "_get_lookup",
    "get_lookups",
    "get_class_lookups",
    "get_instance_lookups",
    "merge_dicts",
)
_TRANSFORM_HOOKS = _NODE_HOOKS.union(_ORDER_HOOKS, ("__new__", "__init__", "__call__", "_parse_expressions"))
_ORDER_OVERRIDES = frozenset(_ORDER_HOOKS)
_ANNOTATION_HOOKS = _TRANSFORM_HOOKS | {"get_source_fields"}
_ANNOTATION_OVERRIDES = _ORDER_OVERRIDES | {"get_source_fields"}
_RANGE_TRANSFORMS = {
    "startswith": "RangeStartsWith",
    "endswith": "RangeEndsWith",
    "isempty": "IsEmpty",
    "lower_inc": "LowerInclusive",
    "lower_inf": "LowerInfinite",
    "upper_inc": "UpperInclusive",
    "upper_inf": "UpperInfinite",
}
_ARRAY_CONSTRUCTOR = (
    *_ORDER_HOOKS,
    "__new__",
    "__init__",
    "__setattr__",
    "__getattribute__",
    "__getattr__",
    "base_field",
    "size",
    "db_collation",
    "from_db_value",
    "_from_db_value",
)


def _output_ordering(field, path):
    """Continue through a transform's stored output field without evaluating descriptors."""
    from ._orm_eligibility import _FIELDS, _field  # noqa: PLC0415 - eligibility uses this module

    if not _field(field, sql_only=True):
        return False
    if type(field) is models.JSONField:
        return _orm_resolved_json.ordering(field, path)
    if type(field) in _FIELDS:
        return _orm_transforms.ordering(field, path)
    return ordering(field, path)


def ordering(field, path):
    """Guard field-specific transforms that are constructed during ORDER BY."""
    column = vars(field).get("cached_col")
    if column is not None and (
        type(column) is not models.expressions.Col or vars(column).get("output_field") is not field
    ):
        return False
    name = path[0]
    if standard(type(field), "fields.ranges", _orm_ranges.BASES, _ORDER_HOOKS):
        module = "fields.ranges"
        transform = _RANGE_TRANSFORMS.get(name)
        if transform is None:
            return False
    elif standard(type(field), "fields.hstore", ("HStoreField",), _ORDER_HOOKS):
        module = "fields.hstore"
        transform = {"keys": "KeysTransform", "values": "ValuesTransform"}.get(name, "KeyTransform")
    else:
        return _array_ordering(field, path)
    exports = vars(sys.modules[_PREFIX + module])
    cls = exports.get(transform)
    if not _ORDER_OVERRIDES.isdisjoint(vars(field)) or not standard(cls, module, (transform,), _TRANSFORM_HOOKS):
        return False
    endpoint = transform in ("RangeStartsWith", "RangeEndsWith")
    if endpoint and type(vars(cls).get("output_field")) is not property:
        return False
    if transform == "KeyTransform":
        if not standard(exports.get("KeyTransformFactory"), module, ("KeyTransformFactory",), _TRANSFORM_HOOKS):
            return False
        # A lookup name (e.g. "startswith") can still be an hstore key.
        # HStoreField only delegates to registered transforms.
        expected = _orm_transforms.class_lookup(type(field), name)
        if expected is not None and (
            type(expected) is not type
            or not issubclass(expected, models.Lookup)
            or issubclass(expected, models.Transform)
        ):
            return False
    else:
        expected = cls
    if not _orm_transforms.registered(field, name, expected):
        return False
    if len(path) == 1:
        return True
    if not _orm_transforms.registered(cls, path[1], None):
        return False
    # Range endpoints inherit the scalar field of the enclosing range.
    output = vars(field).get("base_field") if endpoint else vars(cls).get("output_field")
    return _output_ordering(output, path[1:])


def transform_field(value, name):
    """Read a resolved transform's output without triggering field inference."""
    from ._orm_eligibility import _field  # noqa: PLC0415 - eligibility uses this module

    cls = type(value)
    if not (
        standard(cls, "fields.array", ("SliceTransform", "IndexTransform"), _ANNOTATION_HOOKS)
        or standard(cls, "fields.ranges", ("RangeStartsWith", "RangeEndsWith"), _ANNOTATION_HOOKS)
        or standard(cls, "fields.hstore", ("KeysTransform", "ValuesTransform", "KeyTransform"), _ANNOTATION_HOOKS)
    ):
        return None
    data = vars(value)
    if (
        type(data) is not dict
        or not _ANNOTATION_OVERRIDES.isdisjoint(data)
        or (name is not None and not _orm_transforms.registered(value, name, None))
    ):
        return None
    if cls.__module__ == _PREFIX + "fields.hstore":
        return data.get("output_field", vars(cls).get("output_field"))
    if cls.__name__ == "IndexTransform":
        # The base field is stored on the resolved index, including for
        # multi-dimensional arrays and arrays whose elements are ranges.
        return data.get("base_field") if type(vars(cls).get("output_field")) is property else None
    if cls.__name__ == "SliceTransform" and "output_field" in data:
        return data["output_field"]
    inputs = data.get("source_expressions")
    if type(inputs) is not list or len(inputs) != 1:
        return None
    source = inputs[0]
    if standard(type(source), "fields.array", ("IndexTransform",), _ANNOTATION_HOOKS):
        field = transform_field(source, None)
    else:
        field = _orm_transforms.annotation_field(source, None)
    if cls.__name__ == "SliceTransform":
        return field if standard(type(field), "fields.array", ("ArrayField",), _ORDER_HOOKS) else None
    # RangeStartsWith and RangeEndsWith read lhs.output_field.base_field.
    if (
        type(vars(cls).get("output_field")) is property
        and standard(type(field), "fields.ranges", _orm_ranges.BASES, _ORDER_HOOKS)
        and _field(field, sql_only=True)
    ):
        return vars(field).get("base_field")
    return None


def annotation_ordering(value, path):
    """Validate late PostgreSQL transforms without evaluating output_field."""
    from ._orm_eligibility import _ARRAY_BASES, _field  # noqa: PLC0415 - eligibility uses this module

    cls = type(value)
    if standard(cls, "aggregates.general", ("ArrayAgg", "JSONBAgg"), _TRANSFORM_HOOKS):
        module = "aggregates.general"
    elif standard(cls, "expressions", ("ArraySubquery",), _TRANSFORM_HOOKS):
        module = "expressions"
    else:
        return False
    data = vars(value)
    if type(data) is not dict or not _ORDER_OVERRIDES.isdisjoint(data):
        return False
    if cls.__name__ == "JSONBAgg":
        field = data.get("output_field", vars(cls).get("output_field"))
        return type(field) is models.JSONField and _field(field) and _orm_resolved_json.ordering(field, path)
    if module == "expressions":
        # ArraySubquery caches its result on first use. An existing field
        # may have instance-specific lookups, unlike a fresh ArrayAgg field.
        if "output_field" in data:
            field = data["output_field"]
            return _field(field, sql_only=True) and _array_ordering(field, path)
        source = data.get("query")
    else:
        inputs = data.get("source_expressions")
        if type(inputs) is not list or len(inputs) != 1:
            return False
        source = inputs[0]
    base = _orm_resolved_json.annotation_field(source)
    if base is None:
        base = _orm_transforms.annotation_field(source, path[0], allow_trimmed_column=True, postgres=True)
    if base is None:
        # A single index, length, or slice only consults ArrayField's
        # registry. Don't resolve an arithmetic result to discover its type.
        if not _orm_transforms.inferred_array_element(source):
            return False
    elif not _field(base, sql_only=True):
        return False
    elif (guard := _ARRAY_BASES.get(type(base))) is not None and not guard.unchanged():
        # ArrayField reads the scalar field's collation and converter.
        return False
    # The property constructs an ArrayField on the fly. Validate its class
    # without instantiating it while testing eligibility.
    field = vars(sys.modules[_PREFIX + module]).get("ArrayField")
    return standard(field, "fields.array", ("ArrayField",), _ARRAY_CONSTRUCTOR) and _array_ordering(
        field, path, base=base
    )


def _array_ordering(field, path, *, base=None):
    """Validate late array transform resolution without calling any lookup factory."""
    source = sys.modules.get(_PREFIX + "fields.array")
    if type(source) is not ModuleType:
        return False
    exports = vars(source)
    for index, name in enumerate(path):
        cls = field if type(field) is type else type(field)
        if not standard(cls, "fields.array", ("ArrayField",), _ORDER_HOOKS):
            return False
        if type(field) is not type and not _ORDER_OVERRIDES.isdisjoint(vars(field)):
            return False
        length = exports.get("ArrayLenTransform") if name == "len" else None
        if not _orm_transforms.registered(field, name, length):
            return False
        if name == "len":
            return index == len(path) - 1 and standard(length, "fields.array", ("ArrayLenTransform",), _TRANSFORM_HOOKS)
        parts = name.split("_")
        if len(parts) > 2 or any(not p.isascii() or not p.removeprefix("-").isdigit() for p in parts):
            return False
        transform = "IndexTransform" if len(parts) == 1 else "SliceTransform"
        for symbol in (transform, transform + "Factory"):
            if not standard(exports.get(symbol), "fields.array", (symbol,), _TRANSFORM_HOOKS):
                return False
        if index + 1 < len(path):
            # A transform consults its own registrations before its output
            # field. A slice retains the array type, an index selects a value.
            if not _orm_transforms.registered(exports[transform], path[index + 1], None):
                return False
            if len(parts) == 1:
                field = base if base is not None else vars(field).get("base_field")
                base = None
                return _output_ordering(field, path[index + 1 :])
    return True


def unaccent_chain(transforms):
    """Only Django's stock bilateral transform can be applied to both operands."""
    if type(transforms) is not list or not transforms:
        return False
    cls = transforms[0]
    return (
        standard(cls, "lookups", ("Unaccent",), _NODE_HOOKS)
        and vars(cls).get("bilateral") is True
        and type(vars(cls).get("function")) is str
        and vars(cls)["function"] == "UNACCENT"
        and all(item is cls for item in transforms)
    )


def ordering_inputs(value):
    """Stored operands that Django may resolve again inside an ordering key."""
    cls = type(value)
    if type(cls) is not type:
        return ()
    path = vars(cls).get("__module__")
    if type(path) is not str or not path.startswith(_PREFIX):
        return ()
    module = path[len(_PREFIX) :]
    if not standard(cls, module, _NODES.get(module, ()), _NODE_HOOKS):
        return ()
    # Inspect only raw attributes. The ordinary node walk still validates
    # the expression and rejects any replaced methods on these classes.
    if module == "expressions":
        return ("query",)
    return ("source_expressions", "filter", "order_by", "lhs", "rhs", "config", "weight")


def resolved_kind(value):
    """Identify a checked contrib node using the currently loaded Django classes."""
    cls = type(value)
    if type(cls) is not type:
        return None
    path = vars(cls).get("__module__")
    if type(path) is not str or not path.startswith(_PREFIX):
        return None
    module = path[len(_PREFIX) :]
    names = _NODES.get(module, ())
    if module == "fields.array":
        names += ("ArrayField",)
    elif module == "fields.hstore":
        names += ("HStoreField",)
    elif module == "fields.ranges":
        names += tuple(_orm_ranges.BASES)
    elif module == "search":
        names += ("SearchQueryField", "SearchVectorField", "_Float4Field")
    if _exported(cls, module, names, _PREFIX):
        return "Postgres" + cls.__name__
    return None


_INSTANCE_FUNCTIONS = {
    "CovarPop": ("COVAR_POP", "COVAR_SAMP"),
    "SearchQuery": ("plainto_tsquery", "phraseto_tsquery", "to_tsquery", "websearch_to_tsquery"),
    "SearchRank": ("ts_rank_cd",),
}


_FUNC_SQL = original(models.Func, "as_sql")


def _uses_func(cls):
    return issubclass(cls, models.Func) and getattr_static(cls, "as_sql", None) is _FUNC_SQL


def postgres_defaults(cls):
    """Use contrib's live class guard without importing and registering PostgreSQL lookups."""
    if type(cls) is not type:
        return None
    module = vars(cls).get("__module__")
    if type(module) is not str or not module.startswith(_PREFIX):
        return None
    module = module.removeprefix(_PREFIX)
    if not standard(cls, module, _NODES.get(module, ()), _NODE_HOOKS):
        return None
    aggregate = issubclass(cls, models.Aggregate)
    if not (aggregate or _uses_func(cls)) or getattr_static(cls, "as_postgresql", None) is not None:
        return None
    return literal_defaults(cls, aggregate)


def literal_context(extra):
    """Only exact scalar values can be interpolated without invoking a user formatter."""
    return type(extra) is dict and all(
        type(name) is str and type(type(item)) is type and type(item) in (str, bool, int, float, NoneType)
        for name, item in extra.items()
    )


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
    if type(data) is not dict:
        return False
    if module == "lookups" and cls.__name__ == "Unaccent" and not unaccent_chain([cls]):
        return False
    if module == "fields.ranges" and cls.__name__ == "RangeContainedBy":
        mapping = vars(cls).get("type_mapping")
        if (
            "type_mapping" in data
            or type(mapping) is not dict
            or any(type(k) is not str or type(v) is not str for k, v in mapping.items())
        ):
            return False
    if module == "expressions" and "template" in data:
        # Django 6.0+ copies Subquery.template onto each instance.
        if type(data["template"]) is not str:
            return False
        if not (_INSTANCE_HOOKS - {"template"}).isdisjoint(data):
            return False
    elif not _INSTANCE_HOOKS.isdisjoint(data):
        return False
    if "function" in data and (
        type(data["function"]) is not str or data["function"] not in _INSTANCE_FUNCTIONS.get(cls.__name__, ())
    ):
        return False
    if "extra" in data:
        extra = data["extra"]
        if type(extra) is not dict:
            return False
        # Never bind a formatter or pass an ignored override to a transform.
        if extra and (
            not (issubclass(cls, (models.Aggregate, models.Subquery)) or _uses_func(cls))
            or not literal_context(extra)
            or (issubclass(cls, models.Func) and not constructor_options(data, extra))
        ):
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
