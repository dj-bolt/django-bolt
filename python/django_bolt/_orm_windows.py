"""Describe Window() for a native plan. Rust writes the SQL from the trusted names."""

from __future__ import annotations

from functools import lru_cache

from django.db.models import FloatField, IntegerField, OrderBy, RowRange, Value, ValueRange, Window
from django.db.models import functions as f
from django.db.models.expressions import ExpressionList, OrderByList

from . import _core, _orm_calls, _orm_lists
from ._orm_aggregates import _attributes
from ._orm_hooks import check_cached, class_hooks, constants

# These functions have an output field of their own.
_RANKS = {
    f.CumeDist: ("CUME_DIST", FloatField),
    f.DenseRank: ("DENSE_RANK", IntegerField),
    f.Ntile: ("NTILE", IntegerField),
    f.PercentRank: ("PERCENT_RANK", FloatField),
    f.Rank: ("RANK", IntegerField),
    f.RowNumber: ("ROW_NUMBER", IntegerField),
}
_RANK_STATE = [vars(field) for cls in _RANKS if type(field := vars(cls).get("output_field")) is _RANKS[cls][1]]
_FUNCTIONS = {
    **{cls: name for cls, (name, _) in _RANKS.items()},
    f.FirstValue: "FIRST_VALUE",
    f.Lag: "LAG",
    f.LastValue: "LAST_VALUE",
    f.Lead: "LEAD",
    f.NthValue: "NTH_VALUE",
}
_CLASSES = {name: cls for cls, name in _FUNCTIONS.items()}
_FRAMES = {RowRange: "ROWS", ValueRange: "RANGE"}
_RANGES = {name: cls for cls, name in _FRAMES.items()}
# An argument of a constructor can be one of these expressions.
NODES = frozenset((*_FUNCTIONS, *_FRAMES))
_METHODS = ("__init__", "_parse_expressions", "get_exclusion", "window_frame_start_end")
_FLAGS = ("contains_aggregate", "contains_over_clause")
_ATTRS = frozenset(("partition_by", "order_by", "frame", "source_expression"))
_CALL = frozenset(("source_expressions", "extra"))
_FRAME = frozenset(("start", "end", "exclusion"))
_OPERATIONS = ("window_frame_value", "window_frame_rows_start_end", "window_frame_range_start_end")
_WORDS = {
    "PRECEDING": "PRECEDING",
    "FOLLOWING": "FOLLOWING",
    "UNBOUNDED_PRECEDING": "UNBOUNDED PRECEDING",
    "UNBOUNDED_FOLLOWING": "UNBOUNDED FOLLOWING",
    "CURRENT_ROW": "CURRENT ROW",
}
# The position of an argument that the constructor of a function compares with zero.
_LITERALS = {"NTILE": 0, "LAG": 1, "LEAD": 1, "NTH_VALUE": 1}
_INSTANCE = frozenset((*_OPERATIONS, *_WORDS))
_FEATURES = {"supports_over_clause": True, "only_supports_unbounded_with_preceding_and_following": True}


def checks(methods):
    """Protect the classes of Django that render a window."""
    for cls, (_, output) in _RANKS.items():
        field = vars(cls).get("output_field")
        if type(field) is output:
            yield constants(cls, output_field=field)
        else:
            yield constants({}, output_field=output)
    for cls in _FUNCTIONS:
        yield constants(cls, _FLAGS)
    yield constants(Window, contains_aggregate=False, contains_over_clause=True)
    yield from _orm_lists.node_checks((*_FUNCTIONS, *_FRAMES, Window, OrderByList, OrderBy), (*methods, *_METHODS))


def standard():
    """Check the output fields of the ranks."""
    return all(map(_orm_calls.plain_state, _RANK_STATE))


@lru_cache(maxsize=1)
def _backend(operations, features):
    hooks, flags = class_hooks(operations, _OPERATIONS, **_WORDS), class_hooks(features, (), **_FEATURES)
    return None if hooks is None or flags is None else _core._OrmGuard((*hooks, *flags))


def backend_ok(wrapper):
    """Check the words of a frame, and the features that a window needs."""
    ops, features = wrapper.ops, wrapper.features
    return (
        _INSTANCE.isdisjoint(vars(ops))
        and _FEATURES.keys().isdisjoint(vars(features))
        and check_cached(_backend, type(ops), type(features))
    )


def _state(expr, names, allowed):
    """Return the attributes of an expression that has only these names and the caches of Django."""
    data = _attributes(expr)
    if (
        data is None
        or not data.keys() <= names | allowed
        or data.get("is_summary", False) is not False
        or data.get("contains_over_clause", False) is not False
        or data.get("contains_subquery", False) is not False
        or data.get("possibly_multivalued", False) is not False
        or type(data.get("contains_aggregate", False)) is not bool
        or type(extra := data.get("extra", {})) is not dict
        or extra
    ):
        return None
    return data


def _sources(expr, read, allowed):
    data = _state(expr, _CALL, allowed)
    if data is None or type(sources := data.get("source_expressions")) is not list:
        return None
    trees = tuple(map(read, tuple(sources)))
    return None if None in trees else (data, trees)


def _call(expr, read, allowed, cached):
    """Read a function that only a window can use."""
    if (found := _sources(expr, read, allowed)) is None:
        return None
    data, trees = found
    if not trees and type(expr) not in _RANKS:
        return None
    # A rank keeps its output field on the class.
    if data.keys() & ("output_field", "convert_value") and (type(expr) in _RANKS or not cached(data, expr)):
        return None
    name = _FUNCTIONS[type(expr)]
    if (index := _LITERALS.get(name)) is not None and (
        len(trees) <= index or len(tree := trees[index]) != 2 or tree[0] != "V" or type(tree[1]) is not int
    ):
        return None
    return name, trees


def _bounds(expr, read, allowed):
    """Return the type of a frame and its two limits."""
    data = _state(expr, _FRAME, allowed)
    if data is None or data.get("exclusion") is not None:
        return None
    limits = []
    for name in ("start", "end"):
        if type(value := data.get(name)) is not Value or (tree := read(value)) is None or len(tree) != 2:
            return None
        limits.append(tree[1])
    return _FRAMES[type(expr)], *limits


def describe(expr, read, allowed, cached):
    """Return the function, the partition, the order and the frame of a window, or None.

    ``read`` describes an operand. ``allowed`` names the caches that a resolved expression can have.
    ``cached`` checks the output field in these caches.
    """
    if (data := _state(expr, _ATTRS, allowed)) is None or not cached(data, expr):
        return None
    source, partition, order, frame = map(data.get, ("source_expression", "partition_by", "order_by", "frame"))
    if type(cls := type(source)) is not type:
        return None
    inner = _call(source, read, allowed, cached) if cls in _FUNCTIONS else read(source)
    if inner is None or (inner[0] == "AGG") is (cls in _FUNCTIONS):
        return None
    if partition is not None:
        if type(partition) is not ExpressionList or (found := _sources(partition, read, allowed)) is None:
            return None
        partition = found[1]
    # Django 5.2 writes a space for an empty list.
    if order is not None and not (order := _orm_lists.order_keys(order, OrderByList, read, allowed)):
        return None
    if frame is not None and (type(frame) not in _FRAMES or (frame := _bounds(frame, read, allowed)) is None):
        return None
    return "WIN", inner, partition or (), order or (), frame


def operands(tree):
    """Return the trees that can name a column."""
    _, inner, partition, order, _ = tree
    return *((inner,) if inner[0] == "AGG" else inner[1]), *partition, *(key for key, _ in order)


def restore(tree, read):
    """Build the window again for a Django query."""
    _, inner, partition, order, frame = tree
    if inner[0] == "AGG":
        source = read(inner)
    else:
        name, trees = inner
        # These constructors compare a number. They do not accept Value().
        index = _LITERALS.get(name)
        source = _CLASSES[name](*(item[1] if i == index else read(item) for i, item in enumerate(trees)))
    return Window(
        source,
        partition_by=list(map(read, partition)) or None,
        order_by=_orm_lists.restore_keys(order, read) or None,
        frame=None if frame is None else _RANGES[frame[0]](*frame[1:]),
    )
