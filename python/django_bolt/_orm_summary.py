"""Describe the arguments of aggregate() for a native plan without calling application code."""

from __future__ import annotations

from itertools import chain

import django
from django.db.models import IntegerField, Q
from django.db.models.sql.query import Query

from . import _core, _orm_calls, _orm_expressions, _orm_schema
from ._orm_aggregates import _COUNT_OUTPUT, _FIELD_HOOKS, _SUMMARY_HOOKS
from ._orm_hooks import check_cached, constants, django_hooks, original

_SUBSET = {"orderby_issubset_groupby": original(Query, "orderby_issubset_groupby", property)}
# Query.get_aggregation() moves each operand to the inner query with these methods.
_SUBQUERY_HOOKS = _core._OrmGuard(
    (
        *django_hooks(
            (Query,), ("add_annotation", "append_annotation_mask", "clear_ordering", "set_annotation_mask")
        ).values(),
        constants(
            Query,
            _gen_cols=original(Query, "_gen_cols", classmethod),
            **(_SUBSET if django.VERSION >= (6, 1) else {}),
        ),
    )
)


def inputs(model, args, kwargs):
    """Return each aggregate in the order of QuerySet.aggregate(). Django reports all errors."""
    if (
        type(args) is not tuple
        or type(kwargs) is not dict
        or not (args or kwargs)
        or not _SUMMARY_HOOKS.unchanged()
        or type(_COUNT_OUTPUT) is not IntegerField
        or not _FIELD_HOOKS.isdisjoint(vars(_COUNT_OUTPUT))
        or _orm_schema._options(model) is None
    ):
        return None
    columns = {}
    simple = True
    checked = False
    for alias, expr in chain(kwargs.copy().items(), ((None, arg) for arg in args)):
        if type(cls := type(expr)) is not type or cls not in _orm_expressions._SINGLE:
            # Rust checks that the expression contains an aggregate.
            if (
                type(alias) is not str
                or not alias.isidentifier()
                or not (checked or (checked := _orm_expressions.unchanged_aggregates()))
                or (tree := _orm_expressions._operand(expr, 0)) is None
            ):
                return None
            simple = False
            columns[alias] = alias, None, tree, False, None, None
            continue
        if (aggregate := _orm_expressions._aggregate(expr)) is None:
            return None
        function, tree, distinct, condition, default = aggregate
        if alias is None:
            if tree is None or tree[0] != "F" or condition is not None:
                return None
            alias = f"{tree[1]}__{cls.name.lower()}"
        elif type(alias) is not str or not alias.isidentifier():
            return None
        if default is not None and not _orm_expressions.standard_default(default):
            return None
        simple = simple and condition is None and default is None and (tree is None or tree[0] == "F")
        columns[alias] = alias, function, tree, distinct, condition, default
    if not simple and not _orm_expressions._ANNOTATION_HOOKS.unchanged():
        return None
    return tuple(columns.values())


def resolve(schema, plan, columns):
    """Resolve the columns. Django checks the class of a lookup before it runs one."""
    if (summary := plan.summary(Q, columns)) is None or not schema.resolves_fields():
        return None
    if (lookups := summary.lookups) and not schema.can_filter(lookups):
        return None
    return summary


def empty(qs, columns):
    """Resolve the columns of none(). Only the columns of the model need no other state."""
    if vars(qs._query).get("distinct_fields"):
        return None
    schema = _orm_schema.schema_for(qs.model)
    summary = resolve(schema, schema.plan, columns)
    return summary if summary is not None and summary.known_empty else None


def paths(columns):
    return _orm_expressions.fields(column[:5] for column in columns)


def supported(plan, summary, columns, wrapper):
    """Check the hooks that only this layout or these expressions use."""
    if summary.nested and not _SUBQUERY_HOOKS.unchanged():
        return False
    if summary.has_functions and not (_orm_calls.standard() and _orm_calls.casts(wrapper)):
        return False
    lookups = summary.expression_lookups
    if lookups and not _orm_expressions.unchanged(plan, lookups):
        return False
    compound = any(tree is not None and tree[0] not in ("F", "V") for _, _, tree, *_ in columns)
    if compound and not _orm_expressions._standard_ops(wrapper):
        return False
    if not compound and not summary.has_filters:
        return True
    features = wrapper.features
    return _orm_expressions._FEATURES.isdisjoint(vars(features)) and check_cached(
        _orm_expressions._features, type(features)
    )
