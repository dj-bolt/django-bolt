"""Describe Case, When and the standard database functions without calling application code.

A description is a plain tuple. Rust checks the columns, the types and the conditions.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from decimal import Decimal
from itertools import chain
from uuid import UUID

from django.db.models import (
    AutoField,
    BigAutoField,
    BigIntegerField,
    BooleanField,
    Case,
    CharField,
    DecimalField,
    FloatField,
    Func,
    IntegerField,
    PositiveBigIntegerField,
    PositiveIntegerField,
    PositiveSmallIntegerField,
    Q,
    SmallAutoField,
    SmallIntegerField,
    TextField,
    Transform,
    Value,
    When,
    functions,
)
from django.db.models.expressions import BaseExpression, Expression
from django.utils.functional import cached_property

from . import _core, _orm_functions, _orm_relations, _orm_schema
from ._orm_aggregates import _FIELD_HOOKS, _attributes
from ._orm_hooks import constants, django_hooks, original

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
    functions.Coalesce: "COALESCE",
    functions.NullIf: "NULLIF",
    functions.Greatest: "GREATEST",
    functions.Least: "LEAST",
    functions.Cast: "CAST",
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
}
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
}
_TYPE_NAMES = ("cast_db_type", "db_type", "db_type_parameters", "get_internal_type")
_LITERALS = frozenset((type(None), bool, int, float, str, Decimal))
# Hashing one of these values runs no application code.
PLAIN = _LITERALS | {date, time, timedelta, UUID}
_WHEN = frozenset(("_constructor_args", "condition", "result"))
_CASE = frozenset(("_constructor_args", "cases", "default", "extra"))
_FUNCTION = frozenset(("_constructor_args", "source_expressions", "extra"))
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
# Django keeps the output field of Length on the class.
LENGTH_OUTPUT = vars(functions.Length).get("output_field")
_SQL = {
    Case: ("CASE %(cases)s ELSE %(default)s END", "case_joiner", " "),
    When: ("WHEN %(condition)s THEN %(result)s", "conditional", False),
}


_OWNERS = {base for cls in (*NAMES, Case, When) for base in cls.__mro__[:-1]} - set(BaseExpression.__mro__)
_REGISTRIES = tuple(cls for cls in _OWNERS if issubclass(cls, Transform))
_NO_REGISTRY = _core._OrmGuard(tuple(constants(cls, ("class_lookups",)) for cls in _REGISTRIES))


def _no_lookups():
    """Django leaves an empty registry on a class that loses its last lookup."""
    return _NO_REGISTRY.unchanged() or all(
        (lookups := vars(cls).get("class_lookups")) is None or (type(lookups) is dict and not lookups)
        for cls in _REGISTRIES
    )


def _guard():
    for cls, name in NAMES.items():
        arguments = "%(expressions)s AS %(db_type)s" if cls is functions.Cast else "%(expressions)s"
        if _orm_functions.literal_defaults(cls, False) != (name, f"%(function)s({arguments})", ", "):
            return None
    checks = list(django_hooks((*NAMES, Case, When), _METHODS).values())
    for cls, (template, name, value) in _SQL.items():
        attrs = vars(cls)
        if type(attrs.get("template")) is not str or attrs["template"] != template or attrs.get(name) != value:
            return None
        checks.append(constants(cls, template=attrs["template"], **{name: attrs[name]}))
    present = {
        Expression: {"identity": original(Expression, "identity", cached_property)},
        functions.Length: {"output_field": LENGTH_OUTPUT},
    }
    for owner in _OWNERS:
        values = present.get(owner, {})
        absent = _INHERITED.difference(values)
        checks.append(constants(owner, absent - {"class_lookups"} if owner in _REGISTRIES else absent, **values))
        checks.extend(_orm_functions.guards(owner))
    checks.append(constants(functions.Round, arity=None))
    checks.append(constants(Transform, arity=1, bilateral=False))
    checks.append(constants(Func, arity=None))
    fields = {base for field in OUTPUTS for base in field.__mro__[:-1]}
    checks.extend(_orm_schema._FIELD_CLASSES[base] for base in fields)
    checks.extend(django_hooks(OUTPUTS, ("__new__", "__init__", *_TYPE_NAMES)).values())
    return _core._OrmGuard(tuple(checks))


_HOOKS = _guard()


def standard():
    return (
        _HOOKS is not None
        and _HOOKS.unchanged()
        and _no_lookups()
        and type(LENGTH_OUTPUT) is IntegerField
        and _FIELD_HOOKS.isdisjoint(vars(LENGTH_OUTPUT))
        and "instance_lookups" not in vars(LENGTH_OUTPUT)
    )


def casts(wrapper):
    """Tell if this backend has the type names of Django."""
    types, ops = wrapper.data_types, wrapper.ops
    return (
        all(types.get(name) == value for name, value in _CASTS.items())
        and ops.cast_char_field_without_max_length == "varchar"
        and _CASTS.keys().isdisjoint(ops.cast_data_types)
    )


def supported(cls):
    return cls is Case or cls in NAMES


def output_kind(field):
    """Name a standard output field. An instance can replace its converter or its lookups."""
    if type(cls := type(field)) not in _FIELD_TYPES or (kind := OUTPUTS.get(cls)) is None:
        return None
    attrs = _attributes(field)
    if attrs is None or not _FIELD_HOOKS.isdisjoint(attrs) or attrs.get("instance_lookups"):
        return None
    return kind


def _field(cls, constructor):
    """Find the output field in the arguments of a call."""
    args, options = constructor
    position = 1 if cls is Value or cls is functions.Cast else len(args)
    return args[position] if len(args) > position else options.get("output_field")


def _castable(field):
    attrs = vars(field)
    return (
        type(field) is not DecimalField
        and (type(field) is not CharField or attrs.get("max_length") is None)
        and attrs.keys().isdisjoint(_TYPE_NAMES)
    )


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
    return kind if cls is not functions.Cast or _castable(field) else False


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


def value(expr):
    """Read a Value() that has an output field or a decimal."""
    if (found := _unresolved(expr)) is None:
        return None
    data, constructor = found
    kind = _output(Value, data, constructor)
    if kind is False or data.keys() != {"_constructor_args", "value"} or not is_literal(value := data["value"]):
        return None
    if kind is None:
        if type(value) is not Decimal:
            return "V", value
        kind = "decimal"
    return "V", value, kind, constructor


def call(expr, depth, read, copy_filter):
    """Copy a pristine function or Case. `read` copies its operands, `copy_filter` its conditions."""
    if (found := _unresolved(expr)) is None:
        return None
    data, constructor = found
    if (
        (kind := _output(type(expr), data, constructor)) is False
        or type(data.get("extra")) is not dict
        or data["extra"]
    ):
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
    if data.keys() != _FUNCTION or type(sources := data["source_expressions"]) is not list:
        return None
    args = tuple(read(source, depth + 1) for source in tuple(sources))
    return None if None in args else (NAMES[type(expr)], args, kind, constructor)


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
    if tree[0] != "CASE":
        yield from chain.from_iterable(map(operand, tree[1]))
        return
    for condition, result, _ in tree[1]:
        yield from condition_fields(condition, operand)
        yield from operand(result)
    yield from operand(tree[2])


def condition_fields(condition, operand):
    for key, value in _leaves(condition):
        if type(value) is _core._OrmOperand:
            yield from operand(value.tree)
        yield from _orm_relations.filter_keys(((key, value),), {})


def _leaves(condition):
    for child in condition.children:
        if type(child) is Q:
            yield from _leaves(child)
        else:
            yield child


def _rebuilt(expr, constructor):
    """Django keeps the original arguments of each expression to compare it with another."""
    vars(expr)["_constructor_args"] = constructor
    return expr


def _explicit(cls, constructor):
    field = _field(cls, constructor)
    return {} if field is None else {"output_field": field}


def restore(tree, operand, restore_condition):
    """Build the expression that a description came from."""
    name = tree[0]
    constructor = tree[-1]
    if name == "V":
        return _rebuilt(Value(tree[1], output_field=_field(Value, constructor)), constructor)
    if name == "CASE":
        cases = [
            _rebuilt(When(condition=restore_condition(condition), then=operand(result)), original)
            for condition, result, original in tree[1]
        ]
        return _rebuilt(Case(*cases, default=operand(tree[2]), **_explicit(Case, constructor)), constructor)
    cls = CLASSES[name]
    return _rebuilt(cls(*map(operand, tree[1]), **_explicit(cls, constructor)), constructor)


def resolved(expr, data, read, condition):
    """Read the operands of a resolved function or Case. Also return a probe for its output field."""
    cls = type(expr)
    extra = {} if cls is When else data.get("extra")
    if type(extra) is not dict or extra or (constructor := _constructor(data)) is None:
        return None
    field = _field(cls, constructor)
    kind = None
    if field is not None and (data.get("output_field") is not field or (kind := output_kind(field)) is None):
        return None
    if cls is functions.Cast and not _castable(field):
        return None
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
        tree = NAMES[cls], args, kind, None
        vars(probe).update(source_expressions=sources)
    if field is not None:
        probe = None
    return tree, field, probe
