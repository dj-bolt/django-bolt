"""Lower a concrete union(), intersection() or difference() to one plan.

Django keeps the operands as live queries. The caller and other clones can
share them, so read each operand again for each execution.
"""

from __future__ import annotations

import sys
from typing import Any, NamedTuple

from django.db.models.query import ValuesIterable
from django.db.models.sql.query import Query

from . import _core, _orm_expressions, _orm_projection, _orm_relations, _orm_root, _orm_terminal
from ._orm_eligibility import _ORDER_HOOKS, standard_compiler
from ._orm_hooks import constants, django_hooks, original

_OPERATORS = ("union", "intersection", "difference")
# Bound the work for each read. The plan has the same limit for the operands.
_MAX_OPERANDS = 64
_MAX_DEPTH = 8
_HOOKS = _core._OrmGuard(
    (
        # The compiler adds the ORDER BY columns and applies values() to a clone of an operand.
        *django_hooks((Query,), ("add_select_col", "add_annotation", "set_empty", "clear_ordering", "exists")).values(),
        constants(Query, has_select_fields=original(Query, "has_select_fields", property)),
    )
)
# The result starts as a clone of its first operand. values() can then replace these.
_PROJECTION = (
    "select",
    "values_select",
    "selected",
    "default_cols",
    "annotation_select_mask",
    "extra_select_mask",
    "deferred_loading",
    "select_related",
)
_SHARED = ("distinct", "distinct_fields", "group_by")


class Operand:
    """The parts of a QuerySet that the lowering reads. Django keeps only the Query of an operand."""

    __slots__ = ("_fields", "_iterable_class", "_query", "model")

    def __init__(self, query, fields):
        self._query = query
        self.model = query.model
        self._fields = fields
        self._iterable_class = ValuesIterable


class Lowered(NamedTuple):
    schema: Any
    plan: Any
    operands: tuple = ()
    combinator: str | None = None
    parts: tuple = ()


def is_combined(query):
    """Tell if a set operation made this query. Its keys must be exact strings before a lookup."""
    data = vars(query)
    return len(data) > 3 and all(type(key) is str for key in data) and data.get("combinator") is not None


def _view(query):
    """Find the projection of an operand. The lowering then checks each column."""
    if type(query) is not Query or type(data := vars(query)) is not dict or any(type(key) is not str for key in data):
        return None
    annotations = data.get("annotations")
    if type(annotations) is not dict or (annotations and not _orm_expressions.may_lower(annotations, True)):
        return None
    if (selected := data.get("selected")) is None:
        fields = () if data.get("default_cols", True) is False else None
    elif type(selected) is dict and selected and all(type(name) is str for name in selected):
        fields = tuple(selected)
    else:
        return None
    return Operand(query, fields)


def operands(query):
    """Return a view of each operand, or None if one of them needs a compiler."""
    parts = vars(query).get("combined_queries")
    if type(parts) is not tuple or not 1 < len(parts) <= _MAX_OPERANDS:
        return None
    views = []
    for part in parts:
        if (view := _view(part)) is None:
            return None
        views.append(view)
    return views


def _same_annotations(data, first):
    annotations, others = data["annotations"], first["annotations"]
    return len(annotations) == len(others) and all(
        type(name) is str and others.get(name) is value for name, value in annotations.items()
    )


def _same(data, first, name):
    value, other = data.get(name), first.get(name)
    if value is other:
        return True
    # Query.clone() copies only the mask and the tree of select_related().
    if name == "select_related":
        return (paths := _orm_terminal._selection(value)) is not None and paths == _orm_terminal._selection(other)
    return type(value) is set and type(other) is set and value == other


def _projected(qs, data, schema, plan):
    """Apply a values() call on the result."""
    if qs._fields is None or data.get("group_by") is not None:
        return None
    base = schema.base if type(schema) is _orm_relations.RelatedSchema else schema
    sources = {base._table: ("", base)}
    if len(data["alias_map"]) > 1:
        if (joined := _orm_terminal._joined(base, data["alias_map"], None)) is None:
            return None
        graph, _, sources, _ = joined
        if (joined := plan.with_joins(graph.plan)) is not None:
            schema, plan = graph, joined
    names = _orm_projection.matches(qs, data, base, True, sources)
    if names is None or not _orm_terminal._selected_annotations(data) or (plan := plan.project(names)) is None:
        return None
    return schema, plan


def lower(qs, terminal, depth=0, budget=None):
    """Read a combined query and its operands once. Return None if Django must compile it."""
    if terminal in ("write", "aggregate") or depth == _MAX_DEPTH or (views := operands(qs._query)) is None:
        return None
    if budget is None:
        budget = [_MAX_OPERANDS - 1]
    budget[0] -= len(views) - 1
    if budget[0] < 0:
        return None
    data = _orm_root.read_state(qs._query, qs.model, filtered=True, annotated=True, combined=True)
    if (
        data is None
        or not standard_compiler()
        or not _orm_terminal._HOOKS.unchanged()
        or not _HOOKS.unchanged()
        or not _ORDER_HOOKS.unchanged()
        or type(combinator := data.get("combinator")) is not str
        or combinator not in _OPERATORS
        or type(include_all := data.get("combinator_all")) is not bool
        or type(low := data.get("low_mark", 0)) is not int
        or not 0 <= low <= sys.maxsize
        or ((high := data.get("high_mark")) is not None and (type(high) is not int or not low <= high <= sys.maxsize))
        or type(order := data.get("order_by", ())) is not tuple
        or any(type(key) is not str for key in order)
        or type(extra := data.get("extra_order_by", ())) is not tuple
        or extra
        or type(default := data.get("default_ordering", True)) is not bool
        or type(standard := data.get("standard_ordering", True)) is not bool
    ):
        return None
    parts = []
    for view in views:
        combined = vars(view._query).get("combinator") is not None
        part = lower(view, "operand", depth + 1, budget) if combined else _orm_terminal.lower(view, "operand")
        if part is None:
            return None
        parts.append(part if combined else Lowered(*part))
    first = vars(views[0]._query)
    if (
        qs.model is not views[0].model
        or not _same_annotations(data, first)
        or not all(_same(data, first, name) for name in _SHARED)
    ):
        return None
    schema, plan = parts[0][:2]
    # Only the ORM operators of the live queries apply. Django already cleared the operands.
    plan = plan.combine_queries(combinator, [part.plan for part in parts[1:]], include_all, True)
    if plan is None:
        return None
    if all(_same(data, first, name) for name in _PROJECTION):
        if (qs._fields is None) != (views[0]._fields is None):
            return None
    elif (projected := _projected(qs, data, schema, plan)) is None:
        return None
    else:
        schema, plan = projected
    if order or not default:
        if (ordered := plan.order_by(order)) is None:
            graph = _orm_relations.for_fields(schema, order, order=True)
            if (
                type(graph) is not _orm_relations.RelatedSchema
                or graph is schema
                or not graph.resolves_fields()
                or not graph.accepts(())
                or (plan := plan.with_joins(graph.plan)) is None
                or (ordered := plan.order_by(order)) is None
            ):
                return None
            schema = graph
        plan = ordered
    if not standard and (plan := plan.reverse()) is None:
        return None
    if (low or high is not None) and (plan := plan.slice(low, high)) is None:
        return None
    return Lowered(schema, plan, (), combinator, tuple(parts))
