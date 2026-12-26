"""Describe Django's standard expressions without calling application code."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from functools import lru_cache, partial
from itertools import chain
from types import FunctionType

import django
from django.core.exceptions import FieldError
from django.db.models import (
    Avg,
    BigIntegerField,
    BooleanField,
    Case,
    CharField,
    Count,
    DateField,
    DateTimeField,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OrderBy,
    Q,
    Sum,
    TextField,
    TimeField,
    Value,
    When,
    Window,
)
from django.db.models import aggregates as django_aggregates
from django.db.models import expressions as django_expressions
from django.db.models.aggregates import Aggregate
from django.db.models.expressions import (
    BaseExpression,
    Col,
    CombinedExpression,
    DurationExpression,
    Exists,
    NegatedExpression,
    Ref,
    Star,
    Subquery,
)
from django.db.models.functions import Coalesce
from django.db.models.functions.datetime import TruncBase
from django.db.models.lookups import Lookup
from django.db.models.options import Options
from django.db.models.query import ModelIterable, NamedValuesListIterable, ValuesIterable, ValuesListIterable
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils.functional import cached_property

from . import (
    _core,
    _orm_calls,
    _orm_lists,
    _orm_projection,
    _orm_relations,
    _orm_rows,
    _orm_schema,
    _orm_temporal,
    _orm_windows,
)
from ._orm_aggregates import (
    _AGGREGATE_ATTRS,
    _AGGREGATE_CHECKS,
    _COUNT_OUTPUT,
    _FIELD_HOOKS,
    _FUNCTIONS,
    _SPREADS,
    _attributes,
    _expression_checks,
)
from ._orm_hooks import check_cached, constants, django_hooks, original, stock

if django.VERSION >= (6, 0):
    from django.db.models.aggregates import AggregateFilter

# The aggregates with one operand. An instance contains the function of a spread.
_SINGLE = {**_FUNCTIONS, **_SPREADS}
_CONSTRUCTOR = frozenset(("_constructor_args",))
_OPERATORS = frozenset(("+", "-", "*", "/", "%%", "^"))
_CASTS = {"int": int, "float": float, "decimal": Decimal}
_COMBINED = frozenset(("_constructor_args", "lhs", "rhs", "connector"))
# Django caches these flags on a field's shared column and on each operand.
_QUERY_FLAGS = ("contains_aggregate", "contains_over_clause", "contains_subquery", "possibly_multivalued")
_STATE = frozenset(("_constructor_args", "output_field", "identity", *_QUERY_FLAGS))
_RESOLVED = {
    Col: _STATE | {"alias", "target"},
    Value: _STATE | {"convert_value", "is_summary", "value", "for_save", "_output_field_resolved_to_none"},
    CombinedExpression: _STATE | {"convert_value", "is_summary", "lhs", "rhs", "connector"},
    Case: _STATE | {"convert_value", "is_summary", "cases", "default", "extra"},
    ExpressionWrapper: _STATE | {"convert_value", "is_summary", "expression"},
    **dict.fromkeys(_orm_calls.OPERATORS, _STATE | {"convert_value", "is_summary", "lhs", "rhs", "connector"}),
    **{cls: _STATE | {"convert_value", "is_summary"} | attrs for cls, attrs in _orm_calls.ATTRIBUTES.items()},
}
# The converter of these functions is a method. Only an application can put it on an instance.
_RESOLVED |= {cls: names - {"convert_value"} for cls, names in _RESOLVED.items() if issubclass(cls, TruncBase)}
_RESOLVED_LOOKUP = _STATE | {"convert_value", "is_summary", "lhs", "rhs", "bilateral_transforms"}
_RESOLVED_WHEN = _STATE | {"is_summary", "condition", "result"}
_CACHED_FLAGS = frozenset((*_QUERY_FLAGS, "is_summary", "resolved"))
_INFERRED = {int: IntegerField, float: FloatField, str: CharField, bool: BooleanField}
_RESOLVED_AGGREGATE = _STATE | _AGGREGATE_ATTRS | {"convert_value", "is_summary"}
_RESOLVED_WINDOW = _STATE | {"convert_value", "is_summary"}
_SUBQUERIES = (Exists, NegatedExpression, Subquery, Query)
_STAR = _STATE | {"is_summary"}
_RESOLVED_REF = _STATE | {"refs", "source"}
_ATTRIBUTES = frozenset(
    (
        "lhs",
        "rhs",
        "connector",
        "value",
        "name",
        "output_field",
        "_output_field_or_none",
        "convert_value",
        "contains_aggregate",
    )
)
_EXPRESSION_METHODS = (
    "__getattribute__",
    "__getattr__",
    "__setattr__",
    "__copy__",
    "__getstate__",
    "__setstate__",
    "as_sql",
    "as_postgresql",
    "resolve_expression",
    "_resolve_output_field",
    "get_source_fields",
    "get_source_expressions",
    "set_source_expressions",
    "get_group_by_cols",
    "get_db_converters",
    "get_lookup",
    "get_transform",
    "select_format",
    "copy",
    "get_refs",
    "replace_expressions",
)
_SCALAR_CHECKS = (
    *_expression_checks(),
    *django_hooks((F, Value, CombinedExpression), _EXPRESSION_METHODS).values(),
    constants(Value, _ATTRIBUTES | {"is_summary"}, for_save=False),
    *(constants(owner, ("is_summary",)) for owner in Value.__mro__[1:-1] if owner is not BaseExpression),
    constants(BaseExpression, is_summary=False),
    constants(CombinedExpression, _ATTRIBUTES),
    constants(vars(F), ("name",)),
    # Django converts a constant with the field of its type.
    *(_orm_schema._FIELD_CLASSES[base] for base in {base for cls in _INFERRED.values() for base in cls.__mro__[:-1]}),
)
_SCALAR_HOOKS = _core._OrmGuard(_SCALAR_CHECKS)


_COMPARISONS = {_orm_schema._PLAIN[name]: name for name in ("exact", "gt", "gte", "lt", "lte")}
_NOOP = vars(BaseExpression).get("_convert_value_noop")
_CONVERT_VALUE = vars(BaseExpression)["convert_value"].func
# The code of the converter for each internal type of a field.
_CONVERTERS = {}
_LOOKUP_KEYS = frozenset(("_constructor_args", "lhs", "rhs", "bilateral_transforms"))


def _lookup_guard():
    hooks = django_hooks(_COMPARISONS, _EXPRESSION_METHODS + ("__init__", "get_prep_lhs"))
    attributes = _ATTRIBUTES | {"bilateral_transforms"}
    fields = {base for field in (BooleanField, IntegerField, FloatField) for base in field.__mro__[:-1]}
    output = vars(Lookup).get("output_field")
    if type(output) is not cached_property or not stock("output_field", output.func):
        return None
    checks = [
        *hooks.values(),
        *(_orm_schema._FIELD_CLASSES[base] for base in fields),
        *django_hooks((BooleanField,), ("__new__", "__init__")).values(),
        constants(vars(output), func=output.func),
        constants(Lookup, attributes - {"output_field"}, output_field=output),
    ]
    for cls in hooks:
        if cls is not BaseExpression and cls is not Lookup:
            checks.append(constants(cls, attributes))
    return _core._OrmGuard(tuple(checks))


_LOOKUP_HOOKS = _lookup_guard()
_RENDERERS = frozenset(
    (
        "combine_expression",
        "unification_cast_sql",
        "date_trunc_sql",
        "datetime_trunc_sql",
        "time_trunc_sql",
        "convert_trunc_expression",
        "subtract_temporals",
        "check_expression_support",
    )
)


def _standard_lookup(cls):
    return (
        _LOOKUP_HOOKS is not None
        and _LOOKUP_HOOKS.unchanged()
        and (guard := _orm_schema._LOOKUP_CLASSES[cls]) is not None
        and guard.unchanged()
    )


@lru_cache(maxsize=1)
def _operations(cls):
    return _core._OrmGuard(tuple(django_hooks((cls,), _RENDERERS).values()))


def _standard_ops(wrapper):
    ops = wrapper.ops
    return _RENDERERS.isdisjoint(vars(ops)) and check_cached(_operations, type(ops))


def standard(wrapper) -> bool:
    """Check the backend after the PostgreSQL adapter guard validates its class."""
    return _standard_ops(wrapper) and _SCALAR_HOOKS.unchanged()


def standard_scalars() -> bool:
    return _SCALAR_HOOKS.unchanged()


def _inputs(expr):
    data = _attributes(expr)
    if (
        data is None
        or type(constructor := data.get("_constructor_args")) is not tuple
        or len(constructor) != 2
        or type(args := constructor[0]) is not tuple
        or type(constructor[1]) is not dict
        or constructor[1]
    ):
        return None
    return data, args


def _lookup(expr):
    """A Lookup wraps an unresolved numeric literal in Value before annotation."""
    if not _standard_lookup(type(expr)) or (inputs := _inputs(expr)) is None:
        return None
    data, args = inputs
    if (
        len(args) != 2
        or data.keys() != _LOOKUP_KEYS
        or type(data["bilateral_transforms"]) is not list
        or data["bilateral_transforms"]
    ):
        return None
    operands = []
    for name, arg in zip(("lhs", "rhs"), args, strict=True):
        value = data[name]
        if _raw_operand(name, value, data["lhs"]):
            tree = "V", value
        elif (tree := _operand(value, 0)) is None or (value is not arg and (tree[0] != "V" or tree[1] is not arg)):
            return None
        operands.append(tree)
    # Django keeps a plain number beside a function with a fixed output field.
    if type(data["lhs"]) in _orm_calls.OUTPUT_FIELDS and operands[1][0] == "V" and type(data["rhs"]) is Value:
        return None
    return _COMPARISONS[type(expr)], *operands


def _raw_operand(name, value, lhs):
    return name == "rhs" and type(value) is int and type(lhs) in _orm_calls.OUTPUT_FIELDS


def _operand(expr, depth):
    """Read an operand of an annotation. Unlike an UPDATE, it can contain functions."""
    cls = type(expr)
    if depth <= 12 and type(cls) is type and _orm_calls.supported(cls):
        if not _orm_calls.standard():
            return None
        return _orm_calls.call(expr, depth, _operand, _copy_condition)
    if (tree := _scalar(expr, depth, _operand)) is not None:
        return tree
    if cls is Value and _orm_calls.standard():
        return _orm_calls.value(expr)
    if type(cls) is type and cls in _SINGLE and _standard_aggregates():
        if (aggregate := _aggregate(expr, depth)) is None:
            return None
        return _aggregate_tree(*aggregate)
    # Scope.column() read this operand of a function.
    if cls is _core._OrmSubquery:
        return "S", expr
    return _list(expr, depth) if _orm_lists.supported(cls) and _standard_aggregates() else None


def _list(expr, depth):
    """Read StringAgg() or ArrayAgg(). Its options follow the values of an ordinary aggregate."""
    if depth > 12:
        return None
    found = _orm_lists.describe(expr, lambda item: _operand(item, depth + 1), _CONSTRUCTOR)
    if found is None:
        return None
    data, tree, distinct, options = found
    if (constructor := _orm_lists.constructor(data)) is None or not _condition(
        data["filter"], condition := constructor.get("filter")
    ):
        return None
    return _aggregate_tree(_orm_lists.FUNCTIONS[type(expr)], tree, distinct, condition, data["default"], options)


def _aggregate_tree(function, tree, distinct, condition, default, options=None):
    """Describe an aggregate that is an operand, or that has a default. Django then adds Coalesce."""
    if condition is not None and (condition := _copy_condition(condition)) is None:
        return None
    if default is not None and not standard_default(default):
        return None
    return "AGG", function, tree, distinct, condition, default, options


def _copy_condition(condition):
    """Keep a private copy. An application can change the Q or a list in it later."""

    def copy(_, value):
        cls = type(value)
        if (cls is F or cls is CombinedExpression) and (tree := _scalar(value, 0)) is not None:
            return _core._OrmOperand(tree)
        return value.copy() if cls is list else value

    copied = map_filter((condition,), {}, copy)
    return None if copied is None else copied[0][0]


def _condition_tree(value):
    """Describe a comparison that a filter has in place of a keyword."""
    return _lookup(value) if type(cls := type(value)) is type and cls in _COMPARISONS else None


def _scalar(expr, depth, operand=None):
    cls = type(expr)
    if depth > 12 or (cls is not F and cls is not CombinedExpression and cls is not Value):
        return None
    if (inputs := _inputs(expr)) is None:
        return None
    data, args = inputs
    if cls is not F and "identity" in data:
        # Django hashes expressions while grouping. An unchanged expression
        # can be reused after compilation. Check its cached identity without
        # invoking an application's __eq__ or __hash__.
        identity = data.pop("identity")
        names = ("value", "output_field") if cls is Value else ("lhs", "connector", "rhs", "output_field")
        if type(identity) is not tuple or len(identity) != len(names) + 1 or identity[0] is not cls:
            return None
        for pair, name in zip(identity[1:], names, strict=True):
            if (
                type(pair) is not tuple
                or len(pair) != 2
                or type(pair[0]) is not str
                or pair[0] != name
                or pair[1] is not data.get(name)
            ):
                return None
    if cls is CombinedExpression:
        if (
            len(args) != 3
            or data.keys() != _COMBINED
            or type(args[1]) is not str
            or args[1] not in _OPERATORS
            or args[0] is not data["lhs"]
            or args[1] is not data["connector"]
            or args[2] is not data["rhs"]
            or (lhs := (operand or _scalar)(args[0], depth + 1)) is None
            or (rhs := (operand or _scalar)(args[2], depth + 1)) is None
        ):
            return None
        return args[1], lhs, rhs
    if len(args) != 1 or len(data) != 2:
        return None
    value = args[0]
    if cls is F:
        if type(value) is str and value is data.get("name"):
            return "F", value
    elif (
        "value" in data
        and value is data["value"]
        and (value is None or type(value) is int or type(value) is float or type(value) is str or type(value) is bool)
    ):
        return "V", value
    return None


def scalar(expr):
    """Copy pristine F(), Value(), and arithmetic inputs. Rust checks columns and operators."""
    if not _SCALAR_HOOKS.unchanged():
        return None
    return _scalar(expr, 0)


def _annotation_guard():
    checks = [
        *django_hooks((Options,), ("get_fields", "_get_fields")).values(),
        *django_hooks(
            (Query,), ("add_annotation", "append_annotation_mask", "set_annotation_mask", "set_group_by")
        ).values(),
        *django_hooks((SQLCompiler,), ("get_group_by", "collapse_group_by", "pre_sql_setup")).values(),
        *django_hooks((Aggregate,), ("get_group_by_cols", "get_source_expressions")).values(),
    ]
    if django.VERSION >= (6, 0):
        checks.extend(
            django_hooks(
                (AggregateFilter,), ("as_sql", "as_postgresql", "resolve_expression", "__getattribute__")
            ).values()
        )
        template = vars(AggregateFilter).get("template")
        if type(template) is not str or template != " FILTER (WHERE %(expressions)s)":
            template = object()
        checks.append(
            constants(AggregateFilter, template=template, condition=original(AggregateFilter, "condition", property))
        )
    return _core._OrmGuard((*_SCALAR_CHECKS, *checks))


_ANNOTATION_HOOKS = _annotation_guard()
# _ANNOTATION_HOOKS already checks the shared expression methods.
_AGGREGATE_HOOKS = _core._OrmGuard((*_AGGREGATE_CHECKS, *_orm_lists.checks(_EXPRESSION_METHODS)))
_WINDOW_HOOKS = _core._OrmGuard(tuple(_orm_windows.checks(_EXPRESSION_METHODS)))
# Aggregate.resolve_expression() puts an aggregate that has a default in Coalesce.
_DEFAULT_HOOKS = _core._OrmGuard(
    (
        *django_hooks((Coalesce, Value), (*_EXPRESSION_METHODS, "__init__")).values(),
        constants(vars(django_aggregates), Coalesce=Coalesce, Value=Value),
        constants(
            Coalesce,
            ("__new__", "arg_joiner", "arity", "template", *_ATTRIBUTES),
            function="COALESCE",
            empty_result_set_value=original(Coalesce, "empty_result_set_value", property),
        ),
        constants(Value, empty_result_set_value=original(Value, "empty_result_set_value", property)),
    )
)
_DEFAULTS = frozenset((int, float, str, Decimal))
_AGGREGATES = {name: cls for cls, name in _FUNCTIONS.items()}
for _cls, (_population, _sample) in _SPREADS.items():
    _AGGREGATES[_population] = _cls
    _AGGREGATES[_sample] = partial(_cls, sample=True)
# Only the class lookup registry is consulted for the output fields that Django creates.
_OUTPUT_LOOKUPS = {
    "int4": (_COUNT_OUTPUT, _orm_schema._INTEGER),
    "int8": (object.__new__(BigIntegerField), _orm_schema._INTEGER),
    "float": (object.__new__(FloatField), _orm_schema._PLAIN),
    "text": (object.__new__(CharField), _orm_schema._PLAIN),
    "longtext": (object.__new__(TextField), _orm_schema._PLAIN),
    "bool": (object.__new__(BooleanField), _orm_schema._PLAIN),
    "date": (object.__new__(DateField), _orm_schema._PLAIN),
    "datetime": (object.__new__(DateTimeField), _orm_schema._PLAIN),
    "naive_datetime": (object.__new__(DateTimeField), _orm_schema._PLAIN),
    "time": (object.__new__(TimeField), _orm_schema._PLAIN),
    "duration": (object.__new__(DurationField), _orm_schema._PLAIN),
}
_TRANSFORMS = frozenset(_orm_temporal.TRANSFORMS.values())
_FEATURES = frozenset(
    (
        "allows_group_by_selected_pks",
        "allows_group_by_select_index",
        "allows_group_by_selected_pks_on_model",
        "supports_aggregate_filter_clause",
        "has_native_duration_field",
        "supports_temporal_subtraction",
        "supports_aggregate_order_by_clause",
        "supports_aggregate_distinct_multiple_argument",
    )
)
# Django 5.2 always writes the ORDER BY of an aggregate.
_ORDERED = {"supports_aggregate_order_by_clause": True} if django.VERSION >= (6, 0) else {}


@lru_cache(maxsize=1)
def _features(cls):
    return _core._OrmGuard(
        (
            *django_hooks((cls,), ("allows_group_by_selected_pks_on_model",)).values(),
            constants(
                cls,
                ("allows_group_by_select_index",),
                allows_group_by_selected_pks=True,
                supports_aggregate_filter_clause=True,
                **_ORDERED,
            ),
            constants(
                cls.__base__,
                allows_group_by_select_index=True,
                **({"supports_aggregate_distinct_multiple_argument": True} if _ORDERED else {}),
            ),
        )
    )


def _condition(actual, expected):
    if expected is None:
        return actual is None
    if type(expected) is not Q:
        return False
    if django.VERSION < (6, 0):
        return actual is expected
    if type(actual) is not AggregateFilter or (data := _attributes(actual)) is None:
        return False
    return (
        data.keys() == {"_constructor_args", "source_expressions", "extra"}
        and type(data["extra"]) is dict
        and not data["extra"]
        and type(sources := data["source_expressions"]) is list
        and len(items := tuple(sources)) == 1
        and items[0] is expected
    )


def _function(cls, data):
    """Return the SQL function. Remove it from the attributes of a spread."""
    function = _SINGLE[cls]
    if type(function) is str:
        return function
    name = data.pop("function", None)
    return name if type(name) is str and name in function else None


def _aggregate(expr, depth=0):
    """Accept a single scalar source and an optional immutable Q snapshot in Rust."""
    data = _attributes(expr)
    if data is None or (function := _function(type(expr), data)) is None or data.keys() != _AGGREGATE_ATTRS:
        return None
    constructor = data["_constructor_args"]
    distinct = data["distinct"]
    if (
        type(constructor) is not tuple
        or len(constructor) != 2
        or type(args := constructor[0]) is not tuple
        or not args
        or len(args) > (2 if type(expr) in _SPREADS else 1)
        or type(options := constructor[1]) is not dict
        or type(distinct) is not bool
        or (distinct and type(expr) not in (Count, Avg, Sum))
        or type(data["extra"]) is not dict
        or data["extra"]
        or data.get("order_by") is not None
        or type(sources := data["source_expressions"]) is not list
        or len(items := tuple(sources)) != 1
    ):
        return None
    options = options.copy()
    if type(expr) in _SPREADS and type(args[1] if len(args) == 2 else options.pop("sample", False)) is not bool:
        return None
    if (
        any(type(key) is not str or key not in ("distinct", "filter", "default") for key in options)
        or options.get("default") is not data["default"]
        or options.get("distinct", False) is not distinct
        or not _condition(data["filter"], condition := options.get("filter"))
    ):
        return None
    expr_type = type(expr)
    original_arg = args[0]
    source = items[0]
    if type(original_arg) is str and original_arg == "*":
        if (
            expr_type is not Count
            or type(source) is not Star
            or (attrs := _attributes(source)) is None
            or attrs.keys() != {"_constructor_args"}
        ):
            return None
        tree = None
    else:
        tree = _operand(source, depth)
        if tree is None:
            return None
        if type(original_arg) is str:
            if tree[0] != "F" or tree[1] is not original_arg:
                return None
        elif source is not original_arg:
            return None
    return function, tree, distinct, condition, data["default"]


def standard_default(default):
    return type(cls := type(default)) is type and cls in _DEFAULTS and _DEFAULT_HOOKS.unchanged()


def unchanged_aggregates():
    return _ANNOTATION_HOOKS.unchanged() and _standard_aggregates()


def _standard_aggregates():
    return (
        _AGGREGATE_HOOKS.unchanged()
        and _orm_lists.standard()
        and type(_COUNT_OUTPUT) is IntegerField
        and _FIELD_HOOKS.isdisjoint(vars(_COUNT_OUTPUT))
    )


def unchanged(plan, lookups=None) -> bool:
    if (
        not _ANNOTATION_HOOKS.unchanged()
        or (plan.has_aggregates and not _standard_aggregates())
        or (plan.has_functions and not _orm_calls.standard())
        or (plan.has_windows and not _standard_windows())
    ):
        return False
    if lookups is None:
        if not plan.has_annotations:
            return True
        lookups = plan.expression_lookups()
    for kind, lookup in lookups:
        if kind is None:
            if not _standard_lookup(_orm_schema._PLAIN[lookup]):
                return False
            continue
        field, allowed = _OUTPUT_LOOKUPS[kind]
        cls = allowed[lookup]
        if (
            not _orm_schema._FILTER_CHECKS[type(field)].unchanged()
            or _orm_schema._registered(field, lookup) is not cls
            or not _orm_schema._LOOKUP_CLASSES[cls].unchanged()
        ):
            return False
    return True


def _standard_windows():
    # A window can contain an aggregate and the standard functions.
    return _WINDOW_HOOKS.unchanged() and _orm_windows.standard() and _orm_calls.standard() and _standard_aggregates()


def _window(expr):
    return _orm_windows.describe(
        expr, partial(_operand, depth=1), _CONSTRUCTOR, lambda data, _: "output_field" not in data
    )


def bindings(state, args, kwargs, select):
    """Preserve QuerySet._annotate() alias rules and delegate all errors to Django."""
    if (
        type(args) is not tuple
        or type(kwargs) is not dict
        or type(select) is not bool
        or not (args or kwargs)
        or not unchanged(state.plan)
        or (opts := _orm_schema._options(state.model)) is None
        or opts.get("managed") is not True
    ):
        return None
    inputs = {}
    checked = state.plan.has_aggregates
    values = chain(((None, x) for x in args), kwargs.items()) if args else kwargs.items()
    for alias, expr in values:
        if alias is not None and (type(alias) is not str or "__" in alias):
            return None
        cls = type(expr)
        if type(cls) is type and cls in _SINGLE:
            if not checked:
                if not _standard_aggregates():
                    return None
                checked = True
            if (aggregate := _aggregate(expr)) is None:
                return None
            function, tree, distinct, condition, default = aggregate
            if alias is None:
                if condition is not None or tree is None or tree[0] != "F":
                    return None
                alias = f"{tree[1]}__{cls.name.lower()}"
            if default is not None:
                if (tree := _aggregate_tree(*aggregate)) is None:
                    return None
                function, distinct, condition = None, False, None
        elif cls is _core._OrmSubquery and alias is not None:
            function, tree, distinct, condition = None, ("S", expr), False, None
        else:
            if cls is Q:
                condition = _copy_condition(expr)
                tree = None if condition is None else ("Q", condition)
            elif cls is Window:
                tree = _window(expr) if _standard_windows() else None
            else:
                tree = _condition_tree(expr) or _operand(expr, 0)
            if alias is None or tree is None:
                return None
            function, distinct, condition = None, False, None
        if type(alias) is not str or not alias.isidentifier() or alias in inputs:
            return None
        inputs[alias] = (alias, function, tree, distinct, condition)
    # Include reverse relations and unsupported fields absent from the SQL schema.
    meta = state.model._meta
    if any(alias in meta._forward_fields_map or alias in meta.fields_map for alias in inputs):
        return None
    return tuple(inputs.values())


def _tree_fields(tree):
    if tree[0] == "F":
        yield tree[1]
    elif tree[0] in ("CASE", "Q", "WRAP") or tree[0] in _orm_calls.CLASSES:
        yield from _orm_calls.fields(tree, _tree_fields)
    elif tree[0] == "AGG":
        if tree[2] is not None:
            yield from _tree_fields(tree[2])
        if tree[4] is not None:
            yield from _orm_calls.condition_fields(tree[4], _tree_fields)
        if tree[6] is not None:
            for key, _ in tree[6][1]:
                yield from _tree_fields(key)
    elif tree[0] == "WIN":
        for item in _orm_windows.operands(tree):
            yield from _tree_fields(item)
    elif tree[0] != "V" and tree[0] != "S":
        yield from _tree_fields(tree[1])
        yield from _tree_fields(tree[2])


def stock_output(data, expected):
    # Django may fill either cache while compiling a sibling. Validate
    # only existing values. Reading output_field can construct a Field.
    if "output_field" not in data:
        return "convert_value" not in data
    field = data["output_field"]
    if type(field) is not expected or not _SCALAR_HOOKS.unchanged():
        return False
    attrs = _attributes(field)
    # Django keeps an empty registry after it removes the last lookup of a field.
    if (
        attrs is None
        or not _FIELD_HOOKS.isdisjoint(attrs)
        or (type(lookups := attrs.get("instance_lookups", {})) is not dict or lookups)
    ):
        return False
    if "convert_value" not in data:
        return True
    converter = data["convert_value"]
    if type(converter) is not FunctionType or converter.__closure__ is not None:
        return False
    kind = field.get_internal_type()
    if (code := _CONVERTERS.get(kind)) is None:
        # Use the guarded class method with an already populated field. Never
        # invoke or bind a converter supplied by the caller.
        probe = object.__new__(BaseExpression)
        vars(probe)["output_field"] = field
        code = _CONVERTERS[kind] = _CONVERT_VALUE(probe).__code__
    return converter.__globals__ is vars(django_expressions) and converter.__code__ is code


def _cached_output(data, expr, source=None):
    """Django may fill two caches. Accept only the values that it would find again."""
    if "output_field" not in data and "convert_value" not in data:
        return True
    if type(expr) is Count:
        # Django keeps the output field of Count on the class, not on the instance.
        return stock_output({"output_field": _COUNT_OUTPUT, **data}, IntegerField)
    try:
        output = _inferred_output(data, expr, source)
    except FieldError:
        # Django infers no type if the expression has an explicit output field.
        return False
    return output is not None and stock_output(data, output)


def _inferred_output(data, expr, source):
    """Infer the class of _resolve_output_field(). Do not build a field only to read its class."""
    cls = type(expr)
    if cls is CombinedExpression or cls is DurationExpression:
        return django_expressions._resolve_combined_type(
            data["connector"], type(data["lhs"]._output_field_or_none), type(data["rhs"]._output_field_or_none)
        )
    # A function or a Case accepts several operands.
    field = expr._resolve_output_field() if source is None else source._output_field_or_none
    if field is None:
        return None
    output = type(field)
    if cls is Avg or cls in _SPREADS:
        if issubclass(output, DecimalField):
            return DecimalField
        if issubclass(output, IntegerField):
            return FloatField
    return output


def column_name(data, sources, expr):
    """Return the path of a Col that Django resolved on one of these tables."""
    if type(alias := data.get("alias")) is not str or (source := sources.get(alias)) is None:
        return None
    prefix, table = source
    if alias is not table._table or (i := table._checks.position(data.get("target"))) is None:
        return None
    field, _, column, _ = table._fields[i]
    # ForeignKey.get_col() gives the target field to a fresh Col.
    output = target[1] if (target := table._targets.get(i)) is not None else None
    if output is None and vars(field).get("cached_col") is not expr:
        return None
    if data.get("output_field") is not (field if output is None else output):
        return None
    return prefix, column, field, output


def _resolved_value(data):
    value = data.get("value")
    if not _orm_calls.is_literal(value) or data.get("for_save", False) is not False:
        return None
    inferred = _INFERRED.get(type(value))
    if inferred in (IntegerField, FloatField) and stock_output(data, inferred):
        return "V", value
    if not _orm_calls.standard():
        return None
    if (field := data.get("output_field")) is None:
        if "convert_value" in data:
            return None
        return ("V", value) if (kind := _orm_calls.inferred(value)) is None else ("V", value, kind, None)
    kind = _orm_calls.output_kind(field)
    if kind is None or not stock_output(data, type(field)):
        return None
    return ("V", value) if type(field) is inferred else ("V", value, kind, None)


def _shared_output(data, cls):
    """Django keeps the output field of these expressions on the class."""
    field = _orm_calls.OUTPUT_FIELDS[cls]
    return stock_output({"output_field": field, **data}, type(field))


def _is_copy(item, source):
    """Tell if Django copied an expression that has no application state. Ignore only its own caches."""
    if item is source:
        return True
    if (cls := type(item)) is not type(source) or type(cls) is not type:
        return False
    if cls in _orm_calls.PLAIN:
        return item == source
    if cls is list or cls is tuple:
        return len(item) == len(source) and all(map(_is_copy, item, source))
    if not isinstance(source, (BaseExpression, Lookup, WhereNode)):
        # Only an aggregate with no options has equal dictionaries.
        return cls is dict and not item and not source
    copied, original = _attributes(item), _attributes(source)
    # A copy keeps the constructor arguments of an expression. A lookup or a group of lookups gets new ones.
    if (
        copied is None
        or original is None
        or (
            isinstance(source, BaseExpression)
            and copied.get("_constructor_args", _QUERY_FLAGS) is not original.get("_constructor_args")
        )
    ):
        return False
    for name in copied.keys() | original.keys():
        # A condition does not convert its operand.
        if name == "_constructor_args" or name == "identity" or name == "convert_value":
            continue
        values = [attrs[name] for attrs in (copied, original) if name in attrs]
        if len(values) == 2 and _is_copy(*values):
            continue
        if name == "output_field":
            kinds = set(map(_orm_calls.output_kind, values))
            if len(kinds) != 1 or None in kinds:
                return False
        elif len(values) == 2 or name not in _CACHED_FLAGS or type(values[0]) is not bool:
            return False
    return True


def _resolved_call(expr, data, sources, base, joins, annotations, depth, aggregates):
    if not _orm_calls.standard():
        return None

    def condition(node):
        if type(node) is not WhereNode:
            return None
        known = alias_of if annotations else None
        return base._checks.aggregate_filter(Q, node, _orm_schema.TERMINAL_COMPARISONS, base._targets, joins, known)

    def alias_of(item):
        """Django resolves the tested annotation again when it compiles. Then the condition has a copy."""
        for alias, annotation in annotations.items():
            if annotation is item or _is_copy(item, annotation):
                return alias
        return None

    def read(item):
        return _resolved(item, sources, base, joins, annotations, depth + 1, aggregates)

    found = _orm_calls.resolved(expr, data, read, condition)
    if found is None:
        return None
    tree, field, probe = found
    if field is not None:
        valid = stock_output(data, type(field))
    elif type(expr) in _orm_calls.OUTPUT_FIELDS:
        valid = _shared_output(data, type(expr))
    else:
        valid = _cached_output(data, probe)
    return tree if valid else None


def _resolved(expr, sources, base, joins, annotations=None, depth=0, aggregates=False):
    """Read a resolved operand from its live attributes. Accept only what Django itself resolves.

    Django caches if an expression contains an aggregate. ``aggregates`` is that value of the parent.
    """
    cls = type(expr)
    if aggregates and type(cls) is type and cls in _SINGLE:
        if depth > 12 or (item := _resolved_aggregate(expr, sources, base, joins)) is None:
            return None
        return "AGG", *item, None, None
    # A When can only be an operand of Case.
    allowed = _RESOLVED_WHEN if cls is When and depth else _RESOLVED.get(cls)
    if allowed is None and depth <= 12 and _orm_lists.supported(cls):
        return _resolved_list(expr, sources, base, joins, depth)
    if depth > 12 or allowed is None or (data := _attributes(expr)) is None or not data.keys() <= allowed:
        return None
    # OuterRef() sets possibly_multivalued on the shared column of a field.
    if (
        type(aggregates := data.get("contains_aggregate", aggregates)) is not bool
        or data.get("contains_over_clause", False) is not False
        or data.get("contains_subquery", False) is not False
        or (cls is not Col and data.get("possibly_multivalued", False) is not False)
    ):
        return None
    if cls is Col:
        if (found := column_name(data, sources, expr)) is None:
            return None
        return "F", found[0] + found[1][1]
    # Django does not set this attribute on the operators of dates.
    # Aggregate.resolve_expression() does not resolve the Value() of a default.
    unset = False if cls is Value or cls in _orm_calls.OPERATORS else None
    if data.get("is_summary", unset) is not False:
        return None
    if cls is Value:
        return _resolved_value(data)
    if cls is not CombinedExpression and cls not in _orm_calls.OPERATORS:
        return _resolved_call(expr, data, sources, base, joins, annotations, depth, aggregates)
    connector = data.get("connector")
    if (
        type(connector) is not str
        or connector not in _OPERATORS
        or (lhs := _resolved(data.get("lhs"), sources, base, joins, annotations, depth + 1, aggregates)) is None
        or (rhs := _resolved(data.get("rhs"), sources, base, joins, annotations, depth + 1, aggregates)) is None
    ):
        return None
    # The operands are valid, so Django can infer their stock output type again.
    valid = _shared_output(data, cls) if cls in _orm_calls.OUTPUT_FIELDS else _cached_output(data, expr)
    return (connector, lhs, rhs) if valid else None


def _resolved_lookup(expr, sources, base, joins):
    """Read a comparison of two columns or values that Django selects as a boolean."""
    data = _attributes(expr)
    if (
        not _standard_lookup(type(expr))
        or data is None
        or not data.keys() <= _RESOLVED_LOOKUP
        or data.get("is_summary") is not False
        or any(data.get(flag, False) is not False for flag in _QUERY_FLAGS)
        or type(bilateral := data.get("bilateral_transforms")) is not list
        or bilateral
        or not stock_output(data, BooleanField)
    ):
        return None
    lhs, rhs = data.get("lhs"), data.get("rhs")
    if (left := _resolved(lhs, sources, base, joins, 1)) is None:
        return None
    right = ("V", rhs) if _raw_operand("rhs", rhs, lhs) else _resolved(rhs, sources, base, joins, 1)
    return None if right is None else (_COMPARISONS[type(expr)], left, right)


def operand(expr, sources, base):
    """Describe the right side of a lookup that Django resolved."""
    return _resolved(expr, sources, base, None) if _ANNOTATION_HOOKS.unchanged() else None


def condition(expr, sources, base):
    """Describe a resolved comparison that does not start with a column."""
    if type(expr) not in _COMPARISONS or not _ANNOTATION_HOOKS.unchanged():
        return None
    return _resolved_lookup(expr, sources, base, None)


def _resolved_condition(node, base, joins, hashed):
    """Read a Q that Django selects as a boolean."""
    if (data := _attributes(node)) is None or not stock_output(data, BooleanField):
        return None
    if hashed and not _plain_where(node):
        return None
    condition = base._checks.aggregate_filter(Q, node, _orm_schema.TERMINAL_COMPARISONS, base._targets, joins)
    return None if condition is None else ("Q", condition)


def _same_column(argument, lhs):
    """Django replaces the column of a lookup, but not its argument, when it resolves an annotation again."""
    if type(argument) is not type(lhs) or None in (first := _attributes(argument), second := _attributes(lhs)):
        return False
    if type(argument) is Col:
        return all(first.get(name) is second.get(name) for name in ("alias", "target", "output_field"))
    return (
        type(argument) in _TRANSFORMS
        and type(sources := second.get("source_expressions")) is list
        and len(sources) == 1
        and type(arguments := first.get("_constructor_args")) is tuple
        and len(arguments) == 2
        and type(arguments[0]) is tuple
        and len(arguments[0]) == 1
        and type(arguments[1]) is dict
        and not arguments[1]
        and _same_column(arguments[0][0], sources[0])
    )


def _plain_where(node):
    """ORDER BY hashes the arguments of each lookup."""
    if (data := _attributes(node)) is None or type(children := data.get("children")) is not list:
        return False
    for child in tuple(children):
        if type(child) is WhereNode:
            if not _plain_where(child):
                return False
        elif (
            (data := _attributes(child)) is None
            or type(arguments := data.get("_constructor_args")) is not tuple
            or len(arguments) != 2
            or type(arguments[0]) is not tuple
            or len(arguments[0]) != 2
            or not _same_column(arguments[0][0], data.get("lhs"))
            or not _plain_argument(arguments[0][1])
        ):
            return False
    return True


def _resolved_filter(node, base, joins):
    """Read the condition of an aggregate. Django 6.0 puts it in an AggregateFilter."""
    if node is None:
        return None
    if django.VERSION >= (6, 0):
        if (
            type(node) is not AggregateFilter
            or (data := _attributes(node)) is None
            or not data.keys() <= _STATE | {"source_expressions", "extra", "is_summary", "convert_value"}
            or type(extra := data.get("extra")) is not dict
            or extra
            or type(sources := data.get("source_expressions")) is not list
            or len(sources) != 1
        ):
            return False
        node = sources[0]
    if type(node) is not WhereNode:
        return False
    return base._checks.aggregate_filter(Q, node, _orm_schema.TERMINAL_COMPARISONS, base._targets, joins) or False


def _resolved_list(expr, sources, base, joins, depth):
    """Read StringAgg() or ArrayAgg() after Django resolved it."""
    if not _standard_aggregates():
        return None
    found = _orm_lists.describe(
        expr, lambda item: _resolved(item, sources, base, joins, None, depth + 1), _RESOLVED_AGGREGATE
    )
    if found is None:
        return None
    data, tree, distinct, options = found
    function = _orm_lists.FUNCTIONS[type(expr)]
    if (
        not _aggregate_state(data)
        or data.get("default") is not None
        or (condition := _resolved_filter(data.get("filter"), base, joins)) is False
        or "output_field" in data
    ):
        return None
    if "convert_value" in data and not (
        type(_NOOP) is staticmethod and data["convert_value"] is _NOOP.__func__ and _SCALAR_HOOKS.unchanged()
    ):
        return None
    return "AGG", function, tree, distinct, condition, None, options


def _aggregate_state(data):
    return (
        data.get("is_summary") is False
        and data.get("contains_aggregate", True) is True
        and data.get("contains_over_clause", False) is False
        and data.get("contains_subquery", False) is False
        and data.get("possibly_multivalued", False) is False
    )


def _resolved_aggregate(expr, sources, base, joins):
    """Read an aggregate of one column. Return the inputs that annotate() gives a plan."""
    data = _attributes(expr)
    if (
        data is None
        or (function := _function(type(expr), data)) is None
        or not data.keys() <= _RESOLVED_AGGREGATE
        or not _aggregate_state(data)
        or type(distinct := data.get("distinct")) is not bool
        or type(extra := data.get("extra")) is not dict
        or extra
        or data.get("default") is not None
        or data.get("order_by") is not None
        or type(items := data.get("source_expressions")) is not list
        or len(items) != 1
        or (condition := _resolved_filter(data.get("filter"), base, joins)) is False
    ):
        return None
    source = items[0]
    if type(source) is Star:
        if type(expr) is not Count or (attrs := _attributes(source)) is None or not attrs.keys() <= _STAR:
            return None
        tree = None
    elif (tree := _resolved(source, sources, base, joins)) is None:
        return None
    if not _cached_output(data, expr, source):
        return None
    return function, tree, distinct, condition


def _resolved_window(expr, sources, base, joins, annotations):
    """Read a window after Django resolved it. Its operands can name the aggregates of a group."""
    if not _standard_windows():
        return None

    def read(item):
        return _resolved(item, sources, base, joins, annotations, 1, True)

    return _orm_windows.describe(expr, read, _RESOLVED_WINDOW, _cached_output)


def _plain_argument(arg):
    if type(cls := type(arg)) is not type:
        # Django gives the primary key of an aggregate to the Coalesce() of its default.
        return _orm_calls.output_kind(arg) is not None
    if cls in _orm_calls.PLAIN:
        return True
    if cls is datetime:
        # The hash of an aware datetime calls the methods of its time zone.
        return arg.tzinfo is None or _plain_argument(arg.tzinfo)
    if cls is list or cls is tuple:
        return all(map(_plain_argument, tuple(arg)))
    if cls in _orm_calls.OUTPUTS:
        return _orm_calls.output_kind(arg) is not None
    if type(arg) is Q:
        data = _attributes(arg)
        return (
            data is not None
            and type(children := data.get("children")) is list
            and all(type(child) is Q or (type(child) is tuple and len(child) == 2) for child in children)
            and all(map(_plain_argument, children))
        )
    return (
        (
            cls in (F, Value, CombinedExpression, When, OrderBy)
            or cls in _SINGLE
            or cls in _orm_windows.NODES
            or _orm_calls.supported(cls)
            or _orm_lists.supported(cls)
        )
        and (data := _attributes(arg)) is not None
        and _plain_identity(arg, data)
    )


def _plain_identity(expr, data):
    """ORDER BY and GROUP BY hash each selected expression. Do not skip the hash of a custom argument."""
    key = data.get("identity", (type(expr),))
    return (
        # A key that starts with its own class can never match an ordered column.
        type(key) is tuple
        and len(key) > 0
        and key[0] is type(expr)
        and type(arguments := data.get("_constructor_args")) is tuple
        and len(arguments) == 2
        and type(arguments[0]) is tuple
        and type(arguments[1]) is dict
        and all(type(name) is str for name in arguments[1])
        and all(map(_plain_argument, arguments[0]))
        and all(map(_plain_argument, arguments[1].values()))
    )


def _plain_key(expr, sources):
    """Check the hash of a resolved expression."""
    data = vars(expr)
    if type(expr) is Col:
        _, _, field, output = column_name(data, sources, expr)
        return _orm_projection.ordered_column(expr, data["alias"], field, output)
    if type(expr) not in _orm_calls.OPERATORS:
        return _plain_identity(expr, data)
    # Django makes an operator of dates from its resolved operands.
    key = data.get("identity", (type(expr),))
    return (
        type(key) is tuple
        and len(key) > 0
        and key[0] is type(expr)
        and _plain_key(data["lhs"], sources)
        and _plain_key(data["rhs"], sources)
    )


def may_lower(annotations, operand=False):
    """Reject an unsupported expression before any other check of its query."""
    return all(
        # The live checks of a subquery cost more than its compilation. Only a set operation gains from them.
        type(cls := type(expr)) is type
        and (
            cls in _RESOLVED
            or cls in _SINGLE
            or cls in _COMPARISONS
            or cls is WhereNode
            or cls is Window
            or (operand and cls in _SUBQUERIES)
            or _orm_lists.supported(cls)
        )
        for expr in annotations.values()
    )


def resolved(annotations, sources, base, hashed, joins=None):
    """Describe Django's resolved annotations as inputs for a new plan."""
    if not _ANNOTATION_HOOKS.unchanged():
        return None
    inputs = []
    checked = False
    for alias, expr in annotations.items():
        # Count("id") has the default alias id__count. Do not accept an alias
        # that can also be the key of a lookup or the path of a joined column.
        if type(alias) is not str or (
            "__" in alias and (len(sources) > 1 or alias.rpartition("__")[2] in _orm_schema._PLAIN)
        ):
            return None
        if type(expr) in _SINGLE:
            if not (checked or (checked := _standard_aggregates())):
                return None
            if (item := _resolved_aggregate(expr, sources, base, joins)) is None:
                return None
            function, tree, distinct, condition = item
        elif type(expr) is _core._OrmSubquery:
            inputs.append((alias, None, ("S", expr), False, None))
            continue
        elif type(expr) is WhereNode:
            if (tree := _resolved_condition(expr, base, joins, hashed)) is None:
                return None
            inputs.append((alias, None, tree, False, None))
            continue
        elif (
            tree := (
                _resolved_window(expr, sources, base, joins, annotations)
                if type(expr) is Window
                else _resolved_lookup(expr, sources, base, joins)
                if type(expr) in _COMPARISONS
                else _resolved(expr, sources, base, joins, annotations)
            )
        ) is None:
            return None
        else:
            function, distinct, condition = None, False, None
            if tree[0] == "AGG" or vars(expr).get("contains_aggregate"):
                if not (checked or (checked := _standard_aggregates())):
                    return None
                # Rust checks this against the operands.
                function = True
        if hashed and not _plain_key(expr, sources):
            return None
        inputs.append((alias, function, tree, distinct, condition))
    return tuple(inputs)


def group_names(group, annotations, sources):
    """Name the GROUP BY keys that Query.set_group_by() took from the selected values."""
    if type(group) is not tuple or not group:
        return None
    aliases = {id(expr): alias for alias, expr in annotations.items()}
    names = []
    for expr in group:
        if type(expr) is Ref:
            data = _attributes(expr)
            if (
                data is None
                or not data.keys() <= _RESOLVED_REF
                or type(name := data.get("refs")) is not str
                or name not in annotations
                or data.get("source") is not annotations[name]
            ):
                return None
        elif type(expr) is Col:
            # An annotation can share the column object of a selected value.
            if (
                (data := _attributes(expr)) is None
                or not data.keys() <= _RESOLVED[Col]
                or (found := column_name(data, sources, expr)) is None
            ):
                return None
            name = found[0] + found[1][1]
        elif (name := aliases.get(id(expr))) is None:
            return None
        if name not in names:
            names.append(name)
    return tuple(names)


def fields(inputs):
    """Discover relation paths only if the current schema could not resolve a tree."""
    for _, _, tree, _, condition in inputs:
        if tree is not None:
            yield from _tree_fields(tree)
        if condition is not None:
            yield from _orm_relations.filter_keys((condition,), {})


def plan_for(state, inputs, select):
    plan = state.plan.annotate(Q, inputs, select)
    if plan is not None and state.schema.can_filter(plan.lookups(True)):
        return plan
    return None


def map_filter(args, kwargs, replace):
    """Copy a standard Q tree, replacing only leaf values. Never mutate callers' Qs.

    A leaf that is an expression has no key.
    """
    if type(args) is not tuple or type(kwargs) is not dict or any(type(key) is not str for key in kwargs):
        return None

    def visit(nodes, depth):
        result = []
        for node in nodes:
            if type(node) is tuple and len(node) == 2 and type(node[0]) is str:
                result.append((node[0], replace(node[0], node[1])))
            elif type(node) is Q and depth < 32:
                data = _attributes(node)
                if (
                    data is None
                    or type(children := data.get("children")) is not list
                    or type(connector := data.get("connector")) is not str
                    or type(negated := data.get("negated")) is not bool
                    or (children := visit(children.copy(), depth + 1)) is None
                ):
                    return None
                clone = object.__new__(Q)
                vars(clone).update(children=children, connector=connector, negated=negated)
                result.append(clone)
            else:
                result.append(replace(None, node))
        return tuple(result) if depth == 0 else result

    if (args := visit(args, 0)) is None:
        return None
    return args, {key: replace(key, value) for key, value in kwargs.items()}


def restore_filter(condition, restore_value):
    """Undo a snapshot on Django's private replay tree."""
    for index, child in enumerate(condition.children):
        if type(child) is Q:
            restore_filter(child, restore_value)
        elif type(child) is tuple:
            key, value = child
            condition.children[index] = key, restore_value(value)
        elif type(child) is _core._OrmOperand:
            condition.children[index] = restore_value(child)


def filter_operands(state, args, kwargs):
    """Snapshot F() expressions nested under connectors and negation."""
    if not unchanged(state.plan):
        return None
    trees = []

    def snapshot(key, value):
        if key is None:
            tree = _condition_tree(value)
        else:
            tree = _scalar(value, 0) if type(value) is F or type(value) is CombinedExpression else None
        if tree is not None:
            trees.append(tree)
            return _core._OrmOperand(tree)
        return value

    mapped = map_filter(args, kwargs, snapshot)
    if mapped is None or not trees:
        return None
    return mapped, chain.from_iterable(map(_tree_fields, trees))


def restore_operand(value):
    if type(value) is _core._OrmOperand:
        return restore(value.tree)
    return value


def comparison_inputs(state, kwargs):
    """Snapshot direct F() comparisons in Q's sorted keyword order."""
    if (
        not any(type(value) is F or type(value) is CombinedExpression for value in kwargs.values())
        or any(type(key) is not str for key in kwargs)
        or not unchanged(state.plan)
    ):
        return None
    inputs = []
    for key in sorted(kwargs):
        value = kwargs[key]
        tree = None
        if type(value) is F or type(value) is CombinedExpression:
            tree = _scalar(value, 0)
            if tree is None:
                return None
        inputs.append((key, value, tree))
    return inputs


def comparison_fields(inputs):
    for key, _, tree in inputs:
        if tree is not None:
            yield from _tree_fields(tree)
        yield key


def compare(state, inputs):
    plan = state.plan
    for key, value, tree in inputs:
        plan = plan.filter(Q, (), {key: value}, False) if tree is None else plan.compare(key, tree)
        if plan is None:
            return None
    return plan if state.schema.can_filter(plan.lookups()) else None


def restore(tree, restore_lookups=None):
    if tree is None:
        return "*"
    if tree[0] == "F":
        return F(tree[1])
    if tree[0] == "CASE" or tree[0] in _orm_calls.CLASSES or len(tree) == 4:
        return _orm_calls.restore(
            tree, partial(restore, restore_lookups=restore_lookups), partial(_restore_condition, restore_lookups)
        )
    if tree[0] == "V":
        return Value(tree[1])
    if tree[0] == "S":
        return tree[1].source
    if tree[0] == "Q":
        return _restore_condition(restore_lookups, tree[1])
    if tree[0] == "WIN":
        return _orm_windows.restore(tree, partial(restore, restore_lookups=restore_lookups))
    if tree[0] == "AGG":
        _, function, source, distinct, condition, default, options = tree
        if condition is not None:
            condition = _restore_condition(restore_lookups, condition)
        source = restore(source, restore_lookups)
        if options is not None:
            return _orm_lists.restore(
                function, source, options, restore, distinct=distinct, filter=condition, default=default
            )
        return _AGGREGATES[function](source, distinct=distinct, filter=condition, default=default)
    if tree[0] in _orm_schema._PLAIN:
        _, lhs, rhs = tree
        return _orm_schema._PLAIN[tree[0]](
            restore(lhs), rhs[1] if lhs[0] == "LENGTH" and rhs[0] == "V" else restore(rhs)
        )
    return CombinedExpression(restore(tree[1], restore_lookups), tree[0], restore(tree[2], restore_lookups))


def _restore_condition(restore_lookups, condition):
    def copy(_, value):
        return value.copy() if type(value) is list else restore_operand(value)

    # The plan keeps its own copy for the next replay.
    copied = map_filter((condition,), {}, copy)[0][0]
    if restore_lookups is not None:
        restore_lookups(copied)
    return copied


def replay(query, bindings, select, projected, restore_lookups):
    """Replay into a single fresh Django Query upon inspection or fallback."""
    grouped = False
    for alias, function, tree, distinct, condition in bindings:
        expression = restore(tree, restore_lookups)
        if function is not None:
            if condition is not None:
                restore_lookups(condition)
            expression = _AGGREGATES[function](expression, distinct=distinct, filter=condition)
            grouped = True
        query.add_annotation(expression, alias, select=select)
        grouped = grouped or query.annotations[alias].contains_aggregate
    if grouped:
        if projected:
            query.set_group_by()
        else:
            query.group_by = True


def annotation_lookup(lhs, lookup, value):
    # A registered lookup may have changed since filter() was called.
    allowed = _orm_schema._INTEGER if isinstance(lhs.output_field, IntegerField) else _orm_schema._PLAIN
    if value is None:
        lookup, value = "isnull", True
    return allowed[lookup](lhs, value)


def replay_comparison(query, kwargs, changed):
    key, value = next(iter(kwargs.items()))
    if type(value) is tuple:
        value = restore(value)
    if not changed:
        query.add_q(Q.create(children=[(key, value)]))
        return
    if key in query.annotations:
        alias, lookup = key, "exact"
    else:
        alias, lookup = key.rsplit("__", 1)
    query.add_q(Q(annotation_lookup(query.annotations[alias], lookup, value)))


def _conditional(expr):
    return any(
        type(source) is WhereNode or (source is not None and _conditional(source))
        for source in expr.get_source_expressions()
    )


def retain(query):
    """Leave the state of Django's compiler on the shared annotations.

    Django resolves an annotation again for each filter and for a hidden ORDER BY key.
    This puts a copy of each column in the conditions that all the clones share.
    """
    selected = query.annotation_select
    conditional = [expr for expr in query.annotations.values() if _conditional(expr)]
    if not conditional:
        return
    pending = [query.where]
    while pending:
        node = pending.pop()
        if type(node) is WhereNode:
            pending.extend(node.children)
        elif any(expr is getattr(node, "lhs", None) for expr in conditional):
            node.lhs.resolve_expression(query)
    for key in query.order_by:
        # An F() refers to the annotation itself.
        if type(key) is not str:
            continue
        name = key.removeprefix("-")
        if name in query.annotations and name not in selected and _conditional(expr := query.annotations[name]):
            expr.resolve_expression(query)


def backend_ok(plan, wrapper, lookups):
    if not _standard_ops(wrapper) or not unchanged(plan, lookups):
        return False
    functions = plan.has_functions
    if functions and not _orm_calls.casts(wrapper):
        return False
    if plan.has_windows:
        if not _orm_windows.backend_ok(wrapper):
            return False
    elif not functions and not plan.has_aggregates:
        return True
    features = wrapper.features
    return _FEATURES.isdisjoint(vars(features)) and check_cached(_features, type(features))


def _safe_attributes(model, extras):
    return "_state" not in extras and all(vars(base).keys().isdisjoint(extras) for base in model.__mro__)


class AnnotationRows:
    """Annotate full models after construction and cast PostgreSQL numeric results."""

    __slots__ = ("base", "casts", "extras", "related", "shape")

    def __init__(self, shape, casts, base, extras, related):
        self.shape = shape
        self.related = related
        self.casts = tuple((i, _CASTS.get(kind) or _orm_temporal.converter(kind)) for i, kind in casts)
        self.base = base
        self.extras = extras

    def build(self, qs, rows, alias, *, defer_hooks):
        if not rows:
            return rows
        if not self.extras:
            # A named row already has a class fixed before the query ran.
            iterable = qs._iterable_class if type(self.shape) is tuple else None
            if iterable is ValuesIterable:
                return _core._orm_dict_rows(self.shape, rows, self.casts)
            rows = _core._orm_cast_rows(rows, self.casts)
            if iterable is ValuesListIterable:
                return rows
            return _orm_rows.native_rows(qs, self.shape, rows, alias, defer_hooks=defer_hooks)

        model = qs.model
        if self.related is None:
            scalar = _orm_rows._scalar_model(model, self.base)
            native = scalar is not None
        else:
            native = self.related.unchanged()
        native = native and _safe_attributes(model, self.extras)
        if not native and defer_hooks:
            return None
        if self.casts:
            rows = _core._orm_cast_rows(rows, self.casts)
        mode = getattr(qs, "_fetch_mode", None)
        if native:
            if self.related is not None:
                return _core._orm_related_rows(
                    (model, self.shape), self.related.links, rows, alias, _orm_rows.ModelState, mode, _orm_rows.DEFERRED
                )
            return _core._orm_model_rows(
                model, self.shape, rows, alias, _orm_rows.ModelState, mode, _orm_rows.DEFERRED, scalar
            )
        # A hook installed during the await must see only model columns at init.
        result = []
        size = len(self.base)
        names = list(self.base)
        end = size + len(self.extras)
        if self.related is None:
            from_db = _orm_rows.row_constructor(model, mode)
        for row in rows:
            if self.related is not None:
                # Django populates relation caches before assigning annotations.
                plain = row[:size] + row[end:]
                instance = self.related.django_rows((plain,), alias, mode)[0]
            else:
                instance = from_db(alias, names, row[:size])
            for name, value in zip(self.extras, row[size:end], strict=True):
                setattr(instance, name, value)
            result.append(instance)
        return result


def row_shape(qs, schema, plan, hidden=False):
    names, casts = plan.annotation_shape()
    model_rows = qs._iterable_class is ModelIterable
    if (qs._fields is None) != model_rows or (not qs._fields and not schema.names):
        return None
    fields = plan.loaded or schema.names
    if not _orm_rows.native_supported(qs, fields if model_rows else names):
        return None
    if qs._iterable_class is NamedValuesListIterable and qs._fields and qs._fields != names:
        return None
    extras = names[len(fields) :] if model_rows else ()
    if extras and not _safe_attributes(qs.model, extras):
        return None
    shape = _orm_rows.native_shape(qs, names)
    related = None
    if model_rows and type(schema) is _orm_relations.RelatedSchema and schema.children:
        children = _orm_projection.loaded_children(plan, schema)
        related = _orm_rows.related_children(qs.model, fields, children)
        if related is None or (plan.has_aggregates and any(not table._model._meta.managed for table in schema.tables)):
            return None
    if casts or extras:
        shape = AnnotationRows(shape, casts, fields, extras, related)
    elif related is not None:
        shape = related
    if hidden or plan.distinct_fields == ():
        shape = _orm_rows.ProjectedRows(shape, names, children if related is not None else ())
    if related is not None and schema.conversions:
        # SQLCompiler selects annotations between the root and its related columns.
        names += schema.related_names[len(schema.names) :]
    return _orm_rows.with_converters(shape, names, schema.conversions)
