"""Describe StringAgg() and ArrayAgg() for a native plan. Do not import the contrib module."""

from __future__ import annotations

import sys
from types import ModuleType

import django
from django.db.models import OrderBy, TextField, Value
from django.db.models.expressions import OrderByList

from . import _orm_contrib, _orm_functions, _orm_reuse
from ._orm_aggregates import _AGGREGATE_ATTRS, _FIELD_HOOKS, _attributes
from ._orm_hooks import constants, django_hooks, original

if django.VERSION >= (6, 0):
    from django.db.models.aggregates import AggregateOrderBy, StringAgg, StringAggDelimiter

    _ORDER = AggregateOrderBy
    _CORE = {StringAgg: "STRING_AGG"}
    _CONSTRUCTORS = (
        constants(OrderByList, from_param=original(OrderByList, "from_param", classmethod)),
        constants(AggregateOrderBy, ("from_param",)),
    )
    _NODES = (StringAgg, StringAggDelimiter, AggregateOrderBy, OrderBy)
else:
    _ORDER = OrderByList
    _CORE = {}
    _CONSTRUCTORS = ()
    _NODES = (OrderByList, OrderBy)

_MODULE = "aggregates.general"
_CONTRIB = {"ArrayAgg": "ARRAY_AGG", "StringAgg": "STRING_AGG"}
# The SQL name of each class. The first use of a contrib class adds it.
FUNCTIONS = _CORE.copy()
_ATTRS = _AGGREGATE_ATTRS | {"order_by"}
_OPTIONS = frozenset(("distinct", "filter", "default", "delimiter", "order_by"))
_KEY = frozenset(("nulls_first", "nulls_last", "descending", "expression"))


def checks(methods):
    """Protect the classes of Django that render these aggregates."""
    return node_checks(_NODES, (*methods, "__init__", "_parse_expressions")) + (
        *django_hooks((TextField,), ("__new__", "__init__")).values(),
        *_CONSTRUCTORS,
    )


def node_checks(classes, names):
    """Protect the methods and the SQL text of some expressions."""
    if not all(map(_orm_functions.standard_template, classes)):
        # An application changed the SQL text before Bolt loaded. This check always fails.
        return (constants({}, template=None),)
    return (
        *django_hooks(classes, names).values(),
        *(guard for cls in classes for guard in _orm_functions.guards(cls)),
    )


def supported(cls):
    """Tell if this class is a known list. Look at a contrib class only if the application loaded it."""
    if cls in FUNCTIONS:
        return True
    source = sys.modules.get(_orm_contrib._PREFIX + _MODULE)
    if type(source) is not ModuleType or type(cls) is not type or cls.__name__ not in _CONTRIB:
        return False
    # Django 6 has its own StringAgg. The contrib class only adds a warning.
    if (cls.__name__ == "StringAgg" and _CORE) or not _contrib(cls) or cls.function != _CONTRIB[cls.__name__]:
        return False
    FUNCTIONS[cls] = _CONTRIB[cls.__name__]
    _orm_reuse.add_node(cls)
    return True


def _contrib(cls):
    return _orm_contrib.standard(cls, _MODULE, tuple(_CONTRIB), _orm_contrib._ANNOTATION_HOOKS)


def standard():
    """Check the classes that the checks of the ordinary aggregates do not contain."""
    for cls, function in tuple(FUNCTIONS.items()):
        if cls not in _CORE and not _contrib(cls):
            return False
        if function == "STRING_AGG" and (
            type(field := vars(cls).get("output_field")) is not TextField or not _FIELD_HOOKS.isdisjoint(vars(field))
        ):
            return False
    return True


def _delimiter(cls, source, read, allowed):
    """Django 6 puts the delimiter in an expression of its own."""
    if cls in _CORE:
        if (
            type(source) is not StringAggDelimiter
            or (data := _attributes(source)) is None
            or not data.keys() <= allowed | {"value", "source_expressions", "extra"}
            or type(extra := data.get("extra")) is not dict
            or extra
            or type(sources := data.get("source_expressions")) is not list
            or len(sources) != 1
        ):
            return None
        source = sources[0]
    if type(source) is not Value or (tree := read(source)) is None or type(tree[1]) is not str:
        return None
    return tree


def _order(order, read, allowed):
    return () if order is None else order_keys(order, _ORDER, read, allowed)


def order_keys(order, cls, read, allowed):
    """Return the operand and the direction of each key. None is a key without a direction."""
    if (
        type(order) is not cls
        or (data := _attributes(order)) is None
        or not data.keys() <= allowed | {"source_expressions", "extra"}
        or type(extra := data.get("extra")) is not dict
        or extra
        or type(sources := data.get("source_expressions")) is not list
    ):
        return None
    found = []
    for item in tuple(sources):
        descending = None
        if type(item) is OrderBy:
            if (
                (data := _attributes(item)) is None
                or not data.keys() <= allowed | _KEY
                or data.get("nulls_first") is not None
                or data.get("nulls_last") is not None
                or type(descending := data.get("descending")) is not bool
            ):
                return None
            item = data.get("expression")
        if (tree := read(item)) is None:
            return None
        found.append((tree, descending))
    return tuple(found)


def describe(expr, read, allowed):
    """Return the operand, DISTINCT and the options of a list, or None.

    ``read`` describes an operand. ``allowed`` names the caches that a resolved expression can have.
    """
    cls = type(expr)
    data = _attributes(expr)
    if (
        data is None
        or not data.keys() <= _ATTRS | allowed | ({"delimiter"} if cls in _CORE else set())
        or type(distinct := data.get("distinct")) is not bool
        or type(extra := data.get("extra")) is not dict
        or extra
        or type(sources := data.get("source_expressions")) is not list
        or len(items := tuple(sources)) != (2 if FUNCTIONS[cls] == "STRING_AGG" else 1)
        or (tree := read(items[0])) is None
        or (len(items) == 2 and (delimiter := _delimiter(cls, items[1], read, allowed)) is None)
        or (order := _order(data.get("order_by"), read, allowed)) is None
    ):
        return None
    return data, tree, distinct, (delimiter if len(items) == 2 else None, order)


def constructor(data):
    """Return the keyword arguments of a list that Django did not resolve."""
    if (
        type(arguments := data.get("_constructor_args")) is not tuple
        or len(arguments) != 2
        or type(arguments[0]) is not tuple
        or not arguments[0]
        or type(options := arguments[1]) is not dict
        or any(type(key) is not str for key in options)
        or not options.keys() <= _OPTIONS
        or options.get("default") is not data["default"]
    ):
        return None
    return options


def restore(function, source, options, read, **arguments):
    """Build the aggregate again for a Django query."""
    cls = next(cls for cls, name in FUNCTIONS.items() if name == function)
    delimiter, order = options
    if delimiter is not None:
        # The constructor of Django 5.2 accepts only text.
        arguments["delimiter"] = read(delimiter) if cls in _CORE else delimiter[1]
    return cls(source, order_by=restore_keys(order, read), **arguments)


def restore_keys(keys, read):
    return [
        read(tree) if descending is None else OrderBy(read(tree), descending=descending) for tree, descending in keys
    ]
