"""Custom lookup SQL is application code. Call it only on its Django worker.

The query outside the predicate must pass the normal metadata and compiler
checks. The renderer accepts the private predicate nodes only at a WHERE leaf.
No user callback runs while deciding whether to use this route.
"""

from __future__ import annotations

import asyncio
from abc import ABCMeta
from copy import copy
from inspect import getattr_static
from types import GetSetDescriptorType

from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db.backends.postgresql.compiler import SQLAggregateCompiler, SQLCompiler
from django.db.models import CharField, Exists, Expression, Func, Lookup, Q, Subquery, TextField, Value
from django.db.models.expressions import BaseExpression, Col
from django.db.models.lookups import In, PostgresOperatorLookup
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import AggregateQuery
from django.db.models.sql.where import WhereNode

from . import _orm_extension_fields, _orm_extension_joins, _orm_extension_ordering, _orm_nested
from ._orm_eligibility import _CONTAINERS, _NODES, _ORDER_INPUTS, _SCALARS, can_compile
from ._orm_hooks import stock
from ._orm_projection_extensions import _order_field, _Projections


class Predicate:
    """An opaque application lookup. The enclosing SQL is still built in Rust."""

    __slots__ = ("lookup", "plan")

    contains_aggregate = contains_over_clause = False

    def __init__(self, lookup, plan):
        self.lookup = lookup
        self.plan = plan

    def render(self, compiler):
        # Use the original compiler as context, including its real connection
        # and alias map. Hooks may themselves issue SQL or use compiler.compile.
        _orm_nested.include(compiler)
        self.plan.entered = True
        hook = getattr(self.lookup, "as_postgresql", None) or self.lookup.as_sql
        try:
            sql, params = hook(compiler, compiler.connection)
        except EmptyResultSet:
            return False
        except FullResultSet:
            return True
        return sql, tuple(params)


def _custom(node):
    cls = type(node)
    if type(cls) is not type or not issubclass(cls, Expression):
        return False
    module = vars(cls).get("__module__")
    return type(module) is str and not module.startswith("django.")


def _replace(expr, **changes):
    # Copy stock nodes without re-running lookup preparation, transforms or
    # relabeling. These nodes may refer to applications through their children.
    result = object.__new__(type(expr))
    vars(result).update(object.__getattribute__(expr, "__dict__"), **changes)
    return result


def _text_input(field, value, *, implicit=False):
    """Allow Django to coerce a literal (including a lazy translation) on its owner."""
    cls = type(value)
    if type(field) is not CharField and type(field) is not TextField and not (implicit and field is None):
        return False
    if type(cls) is not type and type(cls) is not ABCMeta:
        return False
    if cls in _SCALARS or cls in _CONTAINERS or cls in _NODES:
        return False
    # An expression or dynamic attribute lookup can change the SQL shape.
    # A data-only value can only affect the parameter prepared by the field.
    return (
        getattr_static(value, "__getattribute__", None) is object.__getattribute__
        and getattr_static(value, "__str__", None) is not object.__str__
        and all(
            getattr_static(value, attr, _MISSING) is _MISSING
            for attr in ("__getattr__", "as_sql", "as_postgresql", "resolve_expression", "get_source_expressions")
        )
    )


_MISSING = object()


def _with_operands(value, children, operands):
    # A literal may need an inert parameter only in the preview. Keep the
    # worker's original function whenever its operands are intact.
    if all(a is b for a, b in zip(children, operands, strict=True)):
        return value
    return _replace(value, source_expressions=operands)


def _operand(value, plan):
    cls = type(value)
    if cls is WhereNode:
        return (yield from _where(value, plan)) or (value, value)
    if cls is Value:
        return value, plan.mask(value)
    if type(cls) is type and cls in _NODES and issubclass(cls, Func):
        # Django can wrap a resolved condition in a stock function, e.g.
        # COALESCE during check-constraint validation. Preserve that wrapper
        # and its other operands in both the preview and the real query.
        children = vars(value).get("source_expressions")
        if type(children) is not list:
            return value, value
        source, preview = [], []
        for child in children:
            left, right = yield child, _operand(child, plan)
            source.append(left)
            preview.append(right)
        return _with_operands(value, children, source), _with_operands(value, children, preview)
    if cls is Query:
        query = value
    elif cls is Exists or cls is Subquery:
        query = vars(value).get("query")
    else:
        return value, value
    if (
        type(query) is not Query
        or not query.subquery
        or query.group_by is not None
        or query.combinator is not None
        or query.select_for_update
        or query.explain_info is not None
    ):
        return value, value
    pair = yield query.where, _where(query.where, plan)
    if pair is None:
        return value, value
    source, preview = copy(query), copy(query)
    source.where, preview.where = pair
    source._bolt_predicate_origin = query
    source._bolt_projections = plan
    if cls is Query:
        return source, preview
    return _replace(value, query=source), _replace(value, query=preview)


def _leaf(node, plan):
    cls = type(node)
    if type(cls) is not type or not issubclass(cls, Lookup):
        return None
    # A backend can override the IN limit, even for stock lookups. Keep
    # batching and transform execution together on the owning connection.
    if _custom(node) or (plan.worker_in and issubclass(cls, In)):
        return Predicate(node, plan), Value(True)
    data = vars(node)
    left, right = data.get("lhs"), data.get("rhs")
    if _custom(left) or _custom(right):
        if cls is PostgresOperatorLookup and not data.get("bilateral_transforms"):
            # Exclusion constraints supply their own expression operands.
            # Rust still validates and emits the PostgreSQL operator.
            return node, _replace(node, lhs=plan.mask(left), rhs=plan.mask(right))
        # A lookup binding a custom transform owns its bilateral and batch
        # processing. Preserve that behavior on the Django worker.
        return Predicate(node, plan), Value(True)
    if (
        cls in _NODES
        and type(left) is Col
        and _text_input(object.__getattribute__(left, "__dict__").get("output_field"), right)
    ):
        return node, _replace(node, rhs="", identity=(cls, id(node)))
    lhs, lhs_check = yield left, _operand(left, plan)
    rhs, rhs_check = yield right, _operand(right, plan)
    if lhs is left and rhs is right:
        if lhs_check is not left or rhs_check is not right:
            return node, _replace(node, lhs=lhs_check, rhs=rhs_check)
        return None
    return _replace(node, lhs=lhs, rhs=rhs), _replace(node, lhs=lhs_check, rhs=rhs_check)


def _row_inputs(cls):
    """Read the shape of a WHERE expression without invoking application hooks."""
    if cls is WhereNode:
        return ("children",)
    if cls not in _NODES and (
        getattr_static(cls, "__getattribute__") is not object.__getattribute__
        or getattr_static(cls, "__getattr__", _MISSING) is not _MISSING
        or type(getattr_static(cls, "__dict__", None)) is not GetSetDescriptorType
    ):
        return None
    aggregate = getattr_static(cls, "contains_aggregate", None)
    window = getattr_static(cls, "contains_over_clause", None)
    if aggregate is False and window is False:
        return ()
    if (aggregate is not False and aggregate is not BaseExpression.contains_aggregate) or (
        window is not False and window is not BaseExpression.contains_over_clause
    ):
        return None
    sources = getattr_static(cls, "get_source_expressions", None)
    if not stock("get_source_expressions", sources):
        return None
    if sources is Lookup.get_source_expressions:
        if getattr_static(cls, "rhs_is_direct_value", None) is not Lookup.rhs_is_direct_value:
            return None
        return ("lhs", "rhs")
    if sources is Func.get_source_expressions:
        return ("source_expressions",)
    if sources is BaseExpression.get_source_expressions:
        return ()
    return _ORDER_INPUTS.get(cls)


def _row_predicates(pending):
    # WhereNode.contains_aggregate and contains_over_clause descend recursively
    # and can call application properties, even on a branch SQL will skip.
    # Check each class once per walk, retaining per-instance hook checks.
    inputs = {}
    seen = set()
    while pending:
        value = pending.pop()
        cls = type(value)
        if cls is Col or cls is Value or cls is Query or id(value) in seen:
            continue
        if type(cls) is not type:
            return False
        seen.add(id(value))
        if cls not in inputs:
            if (names := _row_inputs(cls)) is None:
                return False
            inputs[cls] = names
        data = object.__getattribute__(value, "__dict__")
        if (
            data.get("contains_aggregate", False) is not False
            or data.get("contains_over_clause", False) is not False
            or "get_source_expressions" in data
            or "rhs_is_direct_value" in data
        ):
            return False
        for name in inputs[cls]:
            child = data.get(name)
            if name == "rhs" and issubclass(cls, Lookup):
                if type(type(child)) is type and (type(child) in _SCALARS or type(child) in _CONTAINERS):
                    continue
                if getattr_static(child, "as_sql", _MISSING) is _MISSING:
                    continue
            if type(child) is list:
                pending.extend(child)
            elif child is not None:
                pending.append(child)
    return True


def _group(node):
    data = vars(node)
    children = data.get("children")
    connector = data.get("connector")
    if (
        type(children) is not list
        or type(connector) is not str
        or connector not in ("AND", "OR", "XOR")
        or type(data.get("negated")) is not bool
        or type(data.get("resolved", False)) is not bool
    ):
        return None
    return id(node), iter(children), _replace(node, children=[]), _replace(node, children=[])


def _predicates(where, plan):
    return plan._walk(where, _where(where, plan))


def _where(where, plan):
    # Keep separate copies for application callbacks and compiler validation.
    if type(where) is not WhereNode or (root := _group(where)) is None:
        return None
    stack = [root]
    active = {id(where)}
    leaves = []
    changed = False
    while stack:
        key, children, source, preview = stack[-1]
        child = next(children, _MISSING)
        if child is _MISSING:
            active.remove(key)
            stack.pop()
            continue
        if type(child) is WhereNode:
            if id(child) in active:
                plan.cyclic = True
                return None
            if (group := _group(child)) is None:
                return None
            active.add(id(child))
            stack.append(group)
            _, _, left, right = group
        else:
            leaves.append(child)
            pair = yield child, _leaf(child, plan)
            if pair is None:
                left = right = child
            else:
                changed = True
                left, right = pair
        source.children.append(left)
        preview.children.append(right)
    return root[2:] if changed and _row_predicates(leaves) else None


class _SelectPlan(_Projections):
    literals = False

    def _mask(self, expression, ordering):
        if type(expression) is Value:
            data = object.__getattribute__(expression, "__dict__")
            if _text_input(data.get("output_field"), data.get("value"), implicit=True):
                self.literals = True
                return _replace(expression, value="", identity=(Value, id(expression)))
        if ordering and type(expression) is Q:
            # ORDER BY CASE keeps its keyword operands until SQL compilation.
            children = object.__getattribute__(expression, "__dict__").get("children")
            if type(children) is not list:
                return expression
            preview = []
            changed = False
            for child in children:
                if type(child) is Q:
                    masked = yield child, self._mask(child, True)
                elif type(child) is tuple and len(child) == 2 and type(child[0]) is str:
                    key, value = child
                    field = _order_field(self.preview, key)
                    masked = (key, "") if _text_input(field, value) else child
                else:
                    masked = child
                changed |= masked is not child
                preview.append(masked)
            if changed:
                self.literals = True
                return _replace(expression, children=preview)
        return (yield from super()._mask(expression, ordering))

    def live_where(self, where):
        # A selected expression may add filters to the real compiler.query.
        # Rebuild only the application leaves after selection and ordering.
        pair = _predicates(where, self)
        return pair[0] if pair is not None else where


def _plan(query, *, worker_in=False):
    """Check projection and predicate hooks together, using one inert preview."""
    if (
        type(query.annotations) is not dict
        or query.combinator is not None
        or query.select_for_update
        or query.explain_info is not None
        or query.high_mark is not None
        and query.high_mark < query.low_mark
    ):
        return None
    plan = _SelectPlan(copy(query))
    plan.worker_in = worker_in
    plan.mask_select(query)
    pair = _predicates(query.where, plan)
    if plan.cyclic or (pair is None and not plan.kinds and not plan.literals):
        return None
    source = copy(query)
    if pair is not None:
        source.where, plan.preview.where = pair
    source._bolt_projections = plan
    return source


def _aggregate_query(compiler, *, worker_in=False):
    """Inner SELECT hooks see the original inner compiler, separate from the summary."""
    query = compiler.query
    if type(query) is not AggregateQuery or type(query.inner_query) is not Query:
        return None
    outer = _plan(query, worker_in=worker_in)
    inner = _plan(query.inner_query, worker_in=worker_in)
    if outer is None:
        if inner is None:
            return None
        outer = copy(query)
        outer._bolt_projections = _Projections(copy(query))
    if inner is not None:
        outer.inner_query = inner
        outer._bolt_projections.preview.inner_query = inner._bolt_projections.preview
    return outer


def worker_query(compiler, *, worker_in=False):
    """Use one eligibility check for all worker-only hooks in a SELECT."""
    if asyncio._get_running_loop() is not None:
        return None
    aggregate = type(compiler) is SQLAggregateCompiler
    if aggregate:
        source = _aggregate_query(compiler, worker_in=worker_in)
    elif type(compiler) is SQLCompiler and type(compiler.query) is Query:
        source = _plan(compiler.query, worker_in=worker_in)
    else:
        return None
    if source is not None:
        trusted = copy(compiler)
        trusted.query = source._bolt_projections.preview
        if can_compile(trusted):
            return source
    if aggregate or worker_in:
        return None
    if _orm_extension_fields.converter_query(compiler):
        return compiler.query
    source = _orm_extension_fields.worker_query(compiler)
    if source is not None:
        return source
    source = _orm_extension_joins.worker_query(compiler)
    if source is not None:
        return source
    return _orm_extension_ordering.worker_query(compiler)
