"""Describe Case, When and the standard database functions without calling application code.

A description is a plain tuple. Rust checks the columns, the types and the conditions.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from operator import itemgetter
from types import FunctionType
from uuid import UUID
from zoneinfo import ZoneInfo

from django import VERSION
from django.conf import settings
from django.db.models import (
    AutoField,
    BigAutoField,
    BigIntegerField,
    BooleanField,
    Case,
    CharField,
    DateField,
    DateTimeField,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    FloatField,
    IntegerField,
    PositiveBigIntegerField,
    PositiveIntegerField,
    PositiveSmallIntegerField,
    Q,
    SmallAutoField,
    SmallIntegerField,
    TextField,
    TimeField,
    Transform,
    Value,
    When,
    functions,
)
from django.db.models.expressions import BaseExpression, DurationExpression, Expression, TemporalSubtraction
from django.db.models.functions.datetime import TruncBase
from django.db.models.sql.where import WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_functions, _orm_relations, _orm_schema, _orm_temporal
from ._orm_aggregates import _FIELD_HOOKS, _attributes
from ._orm_hooks import constants, django_hooks, original, stock

NAMES = {
    functions.Lower: "LOWER",
    functions.Upper: "UPPER",
    functions.Trim: "TRIM",
    functions.LTrim: "LTRIM",
    functions.RTrim: "RTRIM",
    functions.Length: "LENGTH",
    functions.Abs: "ABS",
    functions.Ceil: "CEILING",
    functions.Floor: "FLOOR",
    functions.Round: "ROUND",
    functions.Sign: "SIGN",
    functions.Sqrt: "SQRT",
    functions.Exp: "EXP",
    functions.Ln: "LN",
    functions.Mod: "MOD",
    functions.Power: "POWER",
    functions.Coalesce: "COALESCE",
    functions.NullIf: "NULLIF",
    functions.Greatest: "GREATEST",
    functions.Least: "LEAST",
    functions.Cast: "CAST",
    functions.Concat: "CONCAT",
    functions.ConcatPair: "CONCATPAIR",
    functions.Replace: "REPLACE",
    functions.Reverse: "REVERSE",
    functions.Substr: "SUBSTRING",
    functions.Left: "LEFT",
    functions.Right: "RIGHT",
    functions.LPad: "LPAD",
    functions.RPad: "RPAD",
    functions.Repeat: "REPEAT",
    functions.StrIndex: "STRPOS",
    functions.Chr: "CHR",
    functions.Ord: "ASCII",
    **{cls: cls.__name__ for cls in _orm_temporal.FUNCTIONS},
}
# The `function` attribute of the classes that Django does not render by that name.
_FUNCTION_NAMES = {
    functions.Concat: None,
    functions.ConcatPair: "CONCAT",
    functions.StrIndex: "INSTR",
    **dict.fromkeys(_orm_temporal.FUNCTIONS),
}
CLASSES = {name: cls for cls, name in NAMES.items()}
# An output_field argument can only be an instance of these classes.
OUTPUTS = {
    # Django gives the field of an aggregate to the Value() of its default.
    SmallAutoField: "smallauto",
    AutoField: "auto",
    BigAutoField: "bigauto",
    SmallIntegerField: "int2",
    IntegerField: "int4",
    BigIntegerField: "int8",
    PositiveSmallIntegerField: "positive2",
    PositiveIntegerField: "positive4",
    PositiveBigIntegerField: "positive8",
    FloatField: "float",
    DecimalField: "decimal",
    BooleanField: "bool",
    CharField: "text",
    TextField: "longtext",
    DateField: "date",
    DateTimeField: "datetime",
    TimeField: "time",
    DurationField: "duration",
}
# The kind of a Value() without an output field. Rust knows the types of JSON.
_INFERRED = {Decimal: "decimal", date: "date", time: "time", timedelta: "duration"}
_FIELD_TYPES = (type, type(AutoField))
# The PostgreSQL types that Rust renders for Cast. A backend can replace each name.
_CASTS = {
    "SmallIntegerField": "smallint",
    "IntegerField": "integer",
    "BigIntegerField": "bigint",
    "PositiveSmallIntegerField": "smallint",
    "PositiveIntegerField": "integer",
    "PositiveBigIntegerField": "bigint",
    "FloatField": "double precision",
    "BooleanField": "boolean",
    "TextField": "text",
    "DateField": "date",
    "DateTimeField": "timestamp with time zone",
    "TimeField": "time",
    "DurationField": "interval",
}
_CAST_NAMES, _CAST_TYPES = itemgetter(*_CASTS), tuple(_CASTS.values())
# The PostgreSQL types with a size. A backend has a function or a template for each of them.
_SIZES = {
    "CharField": ("_get_varchar_column", "varchar(%(max_length)s)"),
    "DecimalField": ("_get_decimal_column", "numeric(%(max_digits)s, %(decimal_places)s)"),
}
_SIZE_NAMES = itemgetter(*_SIZES)
_TYPE_NAMES = ("cast_db_type", "db_type", "db_type_parameters", "get_internal_type")
_LITERALS = frozenset((type(None), bool, int, float, str, Decimal, date, datetime, time, timedelta))
# Hashing one of these values runs no application code.
PLAIN = _LITERALS - {datetime} | {UUID, ZoneInfo, timezone}
_WHEN = frozenset(("_constructor_args", "condition", "result"))
_CASE = frozenset(("_constructor_args", "cases", "default", "extra"))
_FUNCTION = frozenset(("_constructor_args", "source_expressions", "extra"))
_WRAPPER = frozenset(("_constructor_args", "expression"))
# Django replaces an operator between two dates, or with a duration, by one of these classes.
OPERATORS = (DurationExpression, TemporalSubtraction)
_EXPRESSIONS = (*NAMES, *OPERATORS, Case, When, ExpressionWrapper)
# The attributes that the constructor of each function sets.
ATTRIBUTES = {cls: _FUNCTION | _orm_temporal.ATTRIBUTES.get(cls, frozenset()) for cls in NAMES}
_METHODS = (
    "__init__",
    "__getattribute__",
    "__getattr__",
    "__setattr__",
    "__copy__",
    "__getstate__",
    "__setstate__",
    "as_sql",
    "as_postgresql",
    "resolve_expression",
    "_parse_expressions",
    "_resolve_output_field",
    "get_source_fields",
    "get_source_expressions",
    "set_source_expressions",
    "get_group_by_cols",
    "get_db_converters",
    "select_format",
    "copy",
    "get_refs",
    "replace_expressions",
    "_get_lookup",
    "get_lookup",
    "get_transform",
    "get_lookups",
    "compile",
    "get_tzname",
    "pipes_concat_sql",
    "coalesce",
)
# Only the base expression classes define these. A Transform
# looks for a lookup in its own registry before that of its output field.
_INHERITED = frozenset(
    (
        "_output_field_or_none",
        "class_lookups",
        "contains_aggregate",
        "contains_over_clause",
        "convert_value",
        "identity",
        "output_field",
    )
)
_ARGUMENTS = ("arity", "bilateral", "tzinfo", "kind", "lookup_name")
_SQL = {
    Case: ("CASE %(cases)s ELSE %(default)s END", "case_joiner", " "),
    When: ("WHEN %(condition)s THEN %(result)s", "conditional", False),
}


_OWNERS = {base for cls in _EXPRESSIONS for base in cls.__mro__[:-1]} - set(BaseExpression.__mro__)
# Django registers the comparisons of a year. Rust accepts no lookup on these two classes.
_YEARS = {functions.ExtractYear, functions.ExtractIsoYear}
_REGISTRIES = tuple(cls for cls in _OWNERS - _YEARS if issubclass(cls, Transform))
# Django keeps the output field of these functions on the class.
_CLASS_OUTPUTS = {
    owner: vars(owner)["output_field"] for owner in _OWNERS - {Expression} if "output_field" in vars(owner)
}
OUTPUT_FIELDS = {
    cls: field
    for cls in (*NAMES, *OPERATORS)
    if (field := next((_CLASS_OUTPUTS[c] for c in cls.__mro__ if c in _CLASS_OUTPUTS), None))
}
_SHARED = tuple(_CLASS_OUTPUTS.values())
_SHARED_TYPES = [type(field) for field in _SHARED]
_SHARED_STATE = [vars(field) for field in _SHARED]
# A registry never belongs to the standard state, because an application can fill an empty one.
_SHARED_SIZES = [len(state.keys() - {"instance_lookups"}) for state in _SHARED_STATE]
_NO_REGISTRY = _core._OrmGuard(tuple(constants(cls, ("class_lookups",)) for cls in _REGISTRIES))


def _no_lookups():
    """Django leaves an empty registry on a class that loses its last lookup, and can fill it again."""
    return _NO_REGISTRY.holds() or all(
        (lookups := vars(cls).get("class_lookups")) is None or (type(lookups) is dict and not lookups)
        for cls in _REGISTRIES
    )


def plain_state(state):
    """Accept the empty registry that Django leaves on a field that loses its last lookup."""
    lookups = state.get("instance_lookups", {})
    return _FIELD_HOOKS.isdisjoint(state) and type(lookups) is dict and not lookups


def _standard_outputs():
    """An application can add a converter or a lookup to a field that Django shares."""
    return list(map(type, _SHARED)) == _SHARED_TYPES and (
        list(map(len, _SHARED_STATE)) == _SHARED_SIZES or all(map(plain_state, _SHARED_STATE))
    )


def _guard():
    for cls, name in NAMES.items():
        function = _FUNCTION_NAMES.get(cls, name)
        if vars(cls).get("function", function) != function or not _orm_functions.standard_template(cls):
            return None
    if not all(type(field) in OUTPUTS and plain_state(vars(field)) for field in _SHARED):
        return None
    checks = list(django_hooks(_EXPRESSIONS, _METHODS).values())
    for cls, (template, name, value) in _SQL.items():
        attrs = vars(cls)
        if type(attrs.get("template")) is not str or attrs["template"] != template or attrs.get(name) != value:
            return None
        checks.append(constants(cls, template=attrs["template"], **{name: attrs[name]}))
    present = {
        Expression: {"identity": original(Expression, "identity", cached_property)},
        TruncBase: {"convert_value": original(TruncBase, "convert_value")},
        **{owner: {"output_field": field} for owner, field in _CLASS_OUTPUTS.items()},
    }
    for owner in _OWNERS:
        values = present.get(owner, {})
        absent = _INHERITED.difference(values)
        registered = owner in _REGISTRIES or owner in _YEARS
        checks.append(constants(owner, absent - {"class_lookups"} if registered else absent, **values))
        checks.extend(_orm_functions.guards(owner))
        attrs = vars(owner)
        settled = {name: attrs[name] for name in _ARGUMENTS if name in attrs}
        if any(type(value) not in (int, str, bool, type(None)) for value in settled.values()):
            return None
        checks.append(constants(owner, **settled))
    for cls, unit in _orm_temporal.FUNCTIONS.items():
        if unit and unit not in (vars(cls).get("kind"), vars(cls).get("lookup_name")):
            return None
    fields = {base for field in OUTPUTS for base in field.__mro__[:-1]}
    checks.extend(_orm_schema._FIELD_CLASSES[base] for base in fields)
    checks.extend(django_hooks(OUTPUTS, ("__new__", "__init__", *_TYPE_NAMES)).values())
    return _core._OrmGuard(tuple(checks))


_HOOKS = _guard()


def standard():
    return _HOOKS is not None and _HOOKS.unchanged() and _no_lookups() and _standard_outputs()


@lru_cache(maxsize=4)
def _standard_size(name, value):
    function, template = _SIZES[name]
    return value == template if type(value) is str else stock(function, value) and value.__name__ == function


def casts(wrapper):
    """Tell if this backend has the type names of Django."""
    types, ops = wrapper.data_types, wrapper.ops
    try:
        names, sizes = _CAST_NAMES(types), _SIZE_NAMES(types)
    except KeyError:
        return False
    return (
        names == _CAST_TYPES
        and all(type(size) in (str, FunctionType) for size in sizes)
        and all(map(_standard_size, _SIZES, sizes))
        and ops.cast_char_field_without_max_length == "varchar"
        and _CASTS.keys().isdisjoint(ops.cast_data_types)
        and _SIZES.keys().isdisjoint(ops.cast_data_types)
    )


def supported(cls):
    return cls is Case or cls is ExpressionWrapper or cls in NAMES


def output_kind(field):
    """Name a standard output field. An instance can replace its converter or its lookups."""
    if type(cls := type(field)) not in _FIELD_TYPES or (kind := OUTPUTS.get(cls)) is None:
        return None
    attrs = _attributes(field)
    if attrs is None or not _FIELD_HOOKS.isdisjoint(attrs) or attrs.get("instance_lookups"):
        return None
    return _instant() if kind == "datetime" else kind


def _instant():
    return "datetime" if settings.USE_TZ else "naive_datetime"


# The position of the output field among the arguments of these classes.
_POSITIONS = {
    Value: 1,
    functions.Cast: 1,
    ExpressionWrapper: 1,
    functions.Trunc: 2,
    **{cls: 1 for cls in _orm_temporal.FUNCTIONS if issubclass(cls, TruncBase) and cls is not functions.Trunc},
}


def _field(cls, constructor):
    """Find the output field in the arguments of a call."""
    args, options = constructor
    position = _POSITIONS.get(cls, len(args))
    return args[position] if len(args) > position else options.get("output_field")


def _sizes(field):
    """Read the length, or the precision and the scale, of the type of a Cast. Return False if Django must."""
    attrs = vars(field)
    if not attrs.keys().isdisjoint(_TYPE_NAMES):
        return False
    if type(field) is CharField:
        sizes = (attrs.get("max_length"),)
        return None if sizes == (None,) else type(sizes[0]) is int and sizes
    if type(field) is DecimalField:
        sizes = attrs.get("max_digits"), attrs.get("decimal_places")
        if sizes == (None, None):
            # An older version writes these names of Python in the SQL.
            return VERSION >= (6, 1) and ()
        return type(sizes[0]) is type(sizes[1]) is int and sizes
    return None


def _constructor(data):
    if (
        type(constructor := data.get("_constructor_args")) is not tuple
        or len(constructor) != 2
        or type(constructor[0]) is not tuple
        or type(options := constructor[1]) is not dict
        or any(type(name) is not str for name in options)
    ):
        return None
    return constructor


def _output(cls, data, constructor):
    """Take an explicit output field out of the attributes. Return its name or None, or False."""
    if (field := _field(cls, constructor)) is None:
        return None
    if data.pop("output_field", None) is not field or (kind := output_kind(field)) is None:
        return False
    return kind


def _unresolved(expr):
    """Read the attributes that a constructor sets. Django can add the key that it hashes."""
    if (data := _attributes(expr)) is None or (constructor := _constructor(data)) is None:
        return None
    if "identity" in data:
        identity = data.pop("identity")
        if type(identity) is not tuple or not identity or identity[0] is not type(expr):
            return None
    return data, constructor


def is_literal(value):
    return type(cls := type(value)) is type and cls in _LITERALS


def inferred(value):
    """Name the output field of a decimal or a date in a Value()."""
    return _instant() if type(value) is datetime else _INFERRED.get(type(value))


def _tree(cls, args, kind, field, data, constructor):
    if cls in _orm_temporal.FUNCTIONS:
        if (detail := _orm_temporal.describe(cls, data)) is None:
            return None
        return NAMES[cls], args, kind, detail, constructor
    if cls is functions.Cast and (sizes := _sizes(field)) is not None:
        return None if sizes is False else (NAMES[cls], args, kind, sizes, constructor)
    return NAMES[cls], args, kind, constructor


def value(expr):
    """Read a Value() that has an output field, a decimal or a date."""
    if (found := _unresolved(expr)) is None:
        return None
    data, constructor = found
    kind = _output(Value, data, constructor)
    if kind is False or data.keys() != {"_constructor_args", "value"} or not is_literal(value := data["value"]):
        return None
    if kind is None and (kind := inferred(value)) is None:
        return "V", value
    return "V", value, kind, constructor


def call(expr, depth, read, copy_filter):
    """Copy a pristine function or Case. `read` copies its operands, `copy_filter` its conditions."""
    if (found := _unresolved(expr)) is None:
        return None
    data, constructor = found
    if (kind := _output(type(expr), data, constructor)) is False:
        return None
    if type(expr) is ExpressionWrapper:
        if data.keys() != _WRAPPER:
            return None
        inner = data["expression"]
        inner = copy_filter(inner) if type(inner) is Q else read(inner, depth + 1)
        return None if inner is None else ("WRAP", (inner,), kind, constructor)
    if type(data.get("extra")) is not dict or data["extra"]:
        return None
    if type(expr) is Case:
        if data.keys() != _CASE or type(data["cases"]) is not list:
            return None
        cases = []
        for case in tuple(data["cases"]):
            if type(case) is not When or (item := _when(case, depth, read, copy_filter)) is None:
                return None
            cases.append(item)
        if (default := read(data["default"], depth + 1)) is None:
            return None
        return "CASE", tuple(cases), default, kind, constructor
    if data.keys() != ATTRIBUTES[type(expr)] or type(sources := data["source_expressions"]) is not list:
        return None
    args = tuple(read(source, depth + 1) for source in tuple(sources))
    return None if None in args else _tree(type(expr), args, kind, _field(type(expr), constructor), data, constructor)


def _when(case, depth, read, copy_filter):
    if (found := _unresolved(case)) is None:
        return None
    data, constructor = found
    if (
        data.keys() != _WHEN
        or type(data["condition"]) is not Q
        or (condition := copy_filter(data["condition"])) is None
        or (result := read(data["result"], depth + 1)) is None
    ):
        return None
    return condition, result, constructor


def fields(tree, operand):
    """Name the columns in the order in which Django resolves them. `operand` reads other trees."""
    if tree[0] == "Q":
        yield from condition_fields(tree[1], operand)
        return
    if tree[0] != "CASE":
        for arg in tree[1]:
            yield from condition_fields(arg, operand) if type(arg) is Q else operand(arg)
        return
    for condition, result, _ in tree[1]:
        yield from condition_fields(condition, operand)
        yield from operand(result)
    yield from operand(tree[2])


def condition_fields(condition, operand):
    for leaf in _leaves(condition):
        # An expression without a key stays with Django.
        if type(leaf) is not tuple:
            continue
        key, value = leaf
        if type(value) is _core._OrmOperand:
            yield from operand(value.tree)
        yield from _orm_relations.filter_keys((leaf,), {})


def _leaves(condition):
    for child in condition.children:
        if type(child) is Q:
            yield from _leaves(child)
        else:
            yield child


def _rebuilt(cls, constructor, **state):
    """Django keeps the original arguments of each expression to compare it with another."""
    expr = object.__new__(cls)
    vars(expr).update(state, _constructor_args=constructor)
    if (field := _field(cls, constructor)) is not None:
        expr.output_field = field
    return expr


def restore(tree, operand, restore_condition):
    """Build the expression that a description came from."""
    name = tree[0]
    constructor = tree[-1]
    if name == "V":
        return _rebuilt(Value, constructor, value=tree[1])
    if name == "CASE":
        cases = [
            _rebuilt(When, original, condition=restore_condition(condition), result=operand(result))
            for condition, result, original in tree[1]
        ]
        return _rebuilt(Case, constructor, cases=cases, default=operand(tree[2]), extra={})
    if name == "WRAP":
        inner = tree[1][0]
        inner = restore_condition(inner) if type(inner) is Q else operand(inner)
        return _rebuilt(ExpressionWrapper, constructor, expression=inner)
    cls = CLASSES[name]
    state = {"source_expressions": list(map(operand, tree[1])), "extra": {}}
    if cls in _orm_temporal.FUNCTIONS:
        unit, _, _, tzinfo = tree[3]
        state |= {name: tzinfo if name == "tzinfo" else unit for name in _orm_temporal.ATTRIBUTES[cls]}
    return _rebuilt(cls, constructor, **state)


def resolved(expr, data, read, condition):
    """Read the operands of a resolved function or Case. Also return a probe for its output field."""
    cls = type(expr)
    extra = {} if cls is When or cls is ExpressionWrapper else data.get("extra")
    if type(extra) is not dict or extra or (constructor := _constructor(data)) is None:
        return None
    field = _field(cls, constructor)
    kind = None
    if field is not None and (data.get("output_field") is not field or (kind := output_kind(field)) is None):
        return None
    if cls is ExpressionWrapper:
        if field is None:
            return None
        inner = data.get("expression")
        inner = condition(inner) if type(inner) is WhereNode else read(inner)
        return None if inner is None else (("WRAP", (inner,), kind, None), field, None)
    probe = object.__new__(cls)
    if cls is Case:
        if type(cases := data.get("cases")) is not list:
            return None
        items = tuple(read(case) if type(case) is When else None for case in cases)
        if None in items or (default := read(data.get("default"))) is None:
            return None
        tree = "CASE", items, default, kind, None
        vars(probe).update(cases=cases, default=data["default"])
    elif cls is When:
        if (q := condition(data.get("condition"))) is None or (result := read(data.get("result"))) is None:
            return None
        tree = q, result, None
        vars(probe).update(condition=data["condition"], result=data["result"])
    else:
        if type(sources := data.get("source_expressions")) is not list:
            return None
        args = tuple(map(read, sources))
        if None in args:
            return None
        if (tree := _tree(cls, args, kind, field, data, None)) is None:
            return None
        vars(probe).update(source_expressions=sources)
    if field is not None:
        probe = None
    return tree, field, probe
