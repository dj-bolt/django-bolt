"""Describe the keys of order_by() that are not the name of a column, without calling application code.

A description is a tuple of the expression, a flag for descending order and the position of the nulls.
"""

from __future__ import annotations

from django.db.models import Case, OrderBy, functions
from django.db.models.expressions import CombinedExpression

from . import _core, _orm_calls, _orm_expressions, _orm_functions
from ._orm_eligibility import _ORDER_HOOKS, _ORDER_SHAPES
from ._orm_hooks import constants, django_hooks

_METHODS = ("asc", "desc", "copy", "resolve_expression", "as_sql", "as_postgresql", "get_source_expressions")


def _guard():
    if _orm_functions.literal_defaults(functions.Random, False) != ("RANDOM", "%(function)s(%(expressions)s)", ", "):
        return None
    return _core._OrmGuard(
        (
            *django_hooks((CombinedExpression, Case, functions.Random, *_orm_calls.NAMES), _METHODS).values(),
            *_orm_functions.guards(functions.Random),
            constants(functions.Random, arity=0),
        )
    )


_HOOKS = _guard()


def standard():
    return (
        _HOOKS is not None
        and _HOOKS.unchanged()
        and _ORDER_HOOKS.unchanged()
        and _orm_expressions._ANNOTATION_HOOKS.unchanged()
    )


def is_expression(key):
    """Tell if a key needs a description. "?" is a random order."""
    return type(key) is not str or key == "?"


def inputs(keys):
    """Describe each key for a plan. Return None if only Django can order the rows."""
    if type(keys) is not tuple or not standard():
        return None
    described = tuple(key if type(key) is str else _describe(key) for key in keys)
    return None if None in described else described


def _describe(key):
    descending = False
    nulls = None
    if type(key) is OrderBy:
        data = vars(key)
        if (
            type(data) is not dict
            or data.keys() not in _ORDER_SHAPES
            or type(descending := data["descending"]) is not bool
        ):
            return None
        for name, position in (("nulls_first", "first"), ("nulls_last", "last")):
            if data[name] is True and nulls is None:
                nulls = position
            elif data[name] is not None:
                return None
        key = data["expression"]
    # Django adds a cast to a constant.
    tree = _orm_expressions._operand(key, 0)
    return None if tree is None or tree[0] == "V" else (tree, descending, nulls)


def fields(described):
    """Name the columns of a description."""
    for key in described:
        if type(key) is tuple:
            yield from _orm_expressions._tree_fields(key[0])
        elif key != "?":
            yield key


def conditional(tree):
    """Tell if a description contains a Case."""
    return type(tree) is tuple and (tree[:1] == ("CASE",) or any(map(conditional, tree)))


def unchanged(plan):
    """An application can change an expression after order_by(). Django reads it when it compiles the query."""
    if (found := plan.order_expressions) is None:
        return True
    keys, described = found
    return inputs(keys) == described
