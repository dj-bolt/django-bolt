"""Read Django's built-in Func defaults without binding application descriptors."""

from __future__ import annotations

from inspect import getattr_static
from types import NoneType

from django import VERSION
from django.db.models import Aggregate, Case, Func, OrderBy, Subquery, When, Window, WindowFrame, functions

from ._orm_hooks import constants, original

_CONTEXT = frozenset(("arg_joiner", "function", "template", "filter_template", "case_joiner", "frame_type"))
_STORED = frozenset(("extra", "source_expressions"))
# These overrides still delegate to Func with a different function name,
# argument casts, feature checks or a fixed PostgreSQL template.
_VENDOR_FUNCTIONS = {functions.Mod, functions.Round, functions.Log, functions.StrIndex, functions.JSONArray}
if VERSION >= (6, 1):
    _VENDOR_FUNCTIONS.update((functions.UUID4, functions.UUID7))

_INSTANCE_NAMES = {
    "StdDev": ("STDDEV_SAMP", "STDDEV_POP"),
    "Variance": ("VAR_SAMP", "VAR_POP"),
}


# The ordinary renderer emits these templates directly. A string override
# installed before startup would otherwise pass an identity check forever.
_FUNCTION = "%(function)s(%(expressions)s)"
_AGGREGATE = "%(function)s(%(distinct)s%(expressions)s"
_TEMPLATES = {
    "AggregateFilter": " FILTER (WHERE %(expressions)s)",
    "AggregateOrderBy": " ORDER BY %(expressions)s",
    "Cast": "%(function)s(%(expressions)s AS %(db_type)s)",
    "Collate": "%(expressions)s %(function)s %(collation)s",
    "Concat": "%(expressions)s",
    "ExpressionList": "%(expressions)s",
    "Now": "CURRENT_TIMESTAMP",
    "OrderBy": "%(expression)s %(ordering)s",
    "OrderByList": "ORDER BY %(expressions)s",
    "StringAggDelimiter": "%(expressions)s",
    "Window": "%(expression)s OVER (%(window)s)",
    "RandomUUID": "GEN_RANDOM_UUID()",
    "TransactionNow": "CURRENT_TIMESTAMP",
    "WindowFrame": "%(frame_type)s BETWEEN %(start)s AND %(end)s%(exclude)s",
}


_DISTANCES = {
    "TrigramDistance": " <-> ",
    "TrigramWordDistance": " <<-> ",
    "TrigramStrictWordDistance": " <<<-> ",
}


def standard_template(cls):
    """Check the resolved class default without executing a descriptor."""
    if not issubclass(cls, (Func, Subquery, Case, When, OrderBy, Window, WindowFrame)):
        return True
    if issubclass(cls, (Subquery, Case, When)):
        # These are read directly by the renderer, including literal overrides.
        return type(getattr_static(cls, "template", None)) is str
    if issubclass(cls, Func):
        separator = getattr_static(cls, "arg_joiner", None)
        if type(separator) is not str or separator != _DISTANCES.get(cls.__name__, ", "):
            return False
    if issubclass(cls, Aggregate):
        if VERSION >= (6, 0):
            expected = _AGGREGATE + "%(order_by)s)%(filter)s"
        else:
            wrapper = getattr_static(cls, "filter_template", None)
            if type(wrapper) is not str or wrapper != "%s FILTER (WHERE %%(filter)s)":
                return False
            ordered = cls.__name__ in ("ArrayAgg", "JSONBAgg", "StringAgg")
            expected = _AGGREGATE + (" %(order_by)s)" if ordered else ")")
    elif issubclass(cls, WindowFrame):
        frame = getattr_static(cls, "frame_type", None)
        if cls is not WindowFrame and (
            type(frame) is not str or frame != ("ROWS" if cls.__name__ == "RowRange" else "RANGE")
        ):
            return False
        expected = _TEMPLATES["WindowFrame"]
    else:
        expected = _TEMPLATES.get(cls.__name__, _FUNCTION)
    template = getattr_static(cls, "template", None)
    return type(template) is str and template == expected


def guards(cls):
    """Protect constant SQL metadata in the same guard as each class's SQL methods."""
    if not issubclass(cls, (Func, Subquery, Case, When, OrderBy, Window, WindowFrame)):
        return
    for owner in cls.__mro__[:-1]:
        attrs = vars(owner)
        # Reject descriptors even when installed before Bolt was imported.
        present = {name: attrs[name] for name in _CONTEXT.intersection(attrs) if type(attrs[name]) in (str, NoneType)}
        yield constants(owner, _STORED | _CONTEXT.difference(present), **present)


def constructor_options(data, extra):
    """Only trust literal SQL options that were supplied to the constructor.

    Django retains the original keyword dictionary separately from Func.extra.
    A post-resolution mutation can replace a previously checked fragment.
    Never invoke an application's hashing or equality methods for this check.
    """
    args = data.get("_constructor_args")
    if (
        type(args) is not tuple
        or len(args) != 2
        or type(options := args[1]) is not dict
        or any(type(name) is not str for name in options)
        or any(type(name) is not str for name in extra)
    ):
        return False
    return all(
        key not in extra or (key in options and options[key] is extra[key])
        for key in ("template", "arg_joiner", "function")
    )


def ordinary_instance(cls, data):
    # Django sets the function name at construction for sample statistics.
    if "function" in data and (
        type(data["function"]) is not str or data["function"] not in _INSTANCE_NAMES.get(cls.__name__, ())
    ):
        return False
    if "arg_joiner" in data or "template" in data or "filter_template" in data:
        return False
    extra = data.get("extra")
    return type(extra) is dict and (not extra or constructor_options(data, extra))


def literal_defaults(cls, aggregate):
    names = ("function", "template", "arg_joiner")
    if aggregate:
        names += ("filter_template",)
    values = tuple(getattr_static(cls, key, None) for key in names)
    if any(type(value) not in (str, NoneType) for value in values):
        return None
    return values


def defaults(nodes):
    """Map exact exports to the interpolation rules used by their stock SQL method."""
    scalar, aggregates = {}, {}
    func = original(Func, "as_sql")
    for cls in nodes:
        if not issubclass(cls, Func):
            continue
        aggregate = issubclass(cls, Aggregate)
        if cls not in _VENDOR_FUNCTIONS:
            if getattr_static(cls, "as_postgresql", None) is not None:
                continue
            if not aggregate and getattr_static(cls, "as_sql") is not func:
                continue
        if (context := literal_defaults(cls, aggregate)) is not None:
            target = aggregates if aggregate else scalar
            target[cls] = context
    return scalar, aggregates
