"""Build the queries of count() and exists() without a repeat of Django's resolution."""

from __future__ import annotations

from functools import lru_cache

from django.db.models import Count, Value
from django.db.models.aggregates import Aggregate
from django.db.models.expressions import Star
from django.db.models.sql.query import Query

from . import _core, _orm_aggregates, _orm_expressions, _orm_root
from ._orm_hooks import django_hooks

_COUNT = _core._OrmGuard(
    tuple(
        django_hooks(
            (Query, Count, Aggregate, Star),
            ("get_count", "get_aggregation", "check_alias", "replace_expressions", "identity", "__hash__", "__eq__"),
        ).values()
    )
)
_EXISTS = _core._OrmGuard(
    tuple(django_hooks((Query,), ("exists", "add_annotation", "append_annotation_mask", "check_alias")).values())
)


# Django resolves these two expressions again for each query. Neither
# result refers to the query, and no compiler changes it.
@lru_cache(maxsize=1)
def _constant():
    value = Value(1).resolve_expression(Query(None), allow_joins=True, reuse=None)
    _ = value.output_field
    return value


@lru_cache(maxsize=1)
def _star():
    count = Count("*").resolve_expression(Query(None), allow_joins=True, reuse=None, summarize=True)
    _ = count.output_field
    return count


def exists_query(query):
    """``Query.exists()``, or None if Django must build the query."""
    if (
        type(query) is not Query
        or query.combined_queries
        or query.group_by is True
        or (query.distinct and query.is_sliced)
        or not _EXISTS.unchanged()
        or not _orm_expressions._SCALAR_HOOKS.unchanged()
    ):
        return None
    clone = query.clone()
    clone.clear_select_clause()
    clone.clear_ordering(force=True)
    clone.set_limits(high=1)
    clone.append_annotation_mask(("a",))
    clone.annotations["a"] = _constant()
    return clone


def count_query(query):
    """The query of ``Query.get_count()``, or None if Django must build the query.

    An aggregate, a window, a slice or DISTINCT needs Django's subquery.
    COUNT(*) refers to no annotation, so Django drops all the others.
    """
    if (
        type(query) is not Query
        or query.combinator
        or query.group_by is not None
        or query.is_sliced
        or query.distinct
        or "__count" in query.annotations
        or not _COUNT.unchanged()
        or not _orm_aggregates.standard_count()
        or not _orm_root.standard_terminal("exists")
        or query.where.contains_aggregate
        or query.where.contains_over_clause
    ):
        return None
    for annotation in query.annotations.values():
        if (
            getattr(annotation, "contains_aggregate", True)
            or getattr(annotation, "contains_over_clause", True)
            or getattr(annotation, "set_returning", False)
        ):
            return None
    clone = query.clone()
    clone.select = ()
    clone.selected = None
    clone.default_cols = False
    clone.extra = {}
    clone.annotations = {"__count": _star()}
    clone.set_annotation_mask(("__count",))
    clone.clear_ordering(force=True)
    clone.select_for_update = False
    clone.select_related = False
    return clone
