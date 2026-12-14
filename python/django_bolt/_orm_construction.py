"""Construct private QuerySets for single-row reads using Django's query APIs."""

from __future__ import annotations

from typing import Any

from django.db.models import QuerySet
from django.db.models.sql.query import Query

from . import _orm_native
from ._orm_hooks import standard_q
from ._orm_queryset import add_local_lookup, standard_queryset

_FILTER = QuerySet.filter
_FILTER_OR_EXCLUDE = QuerySet._filter_or_exclude
_FILTER_INPLACE = QuerySet._filter_or_exclude_inplace
_ORDER_BY = QuerySet.order_by


def filter_for_read(queryset: QuerySet, /, *args: Any, **kwargs: Any) -> QuerySet:
    """Avoid building Q trees and promoting joins for a single local equality."""
    if (
        standard_queryset(queryset)
        and QuerySet.filter is _FILTER
        and standard_q()
        and QuerySet._filter_or_exclude in (_FILTER_OR_EXCLUDE, _orm_native.filter_rows)
        and QuerySet._filter_or_exclude_inplace is _FILTER_INPLACE
        and not args
        and len(kwargs) == 1
        and not queryset._defer_next_filter
        and getattr(queryset, "_cloning_enabled", True)
    ):
        key, value = next(iter(kwargs.items()))
        source = queryset.query
        opts = queryset.model._meta
        field = opts.pk if key == "pk" else opts._forward_fields_map.get(key)
        if (
            type(source) is Query
            and not source.is_sliced
            and not source.combinator
            and not source.annotations
            and not source._filtered_relations
            and len(source.alias_map) <= 1
            and not opts.parents
            and type(field).__module__ == "django.db.models.fields"
            and field.concrete
            and not field.is_relation
            and field.model is queryset.model
            and not key.startswith("_")
            and "__" not in key
            and type(value) in (str, int, float, bool, bytes, type(None))
        ):
            clone = queryset._chain()
            add_local_lookup(clone.query, field, value)
            return clone
    return queryset.filter(*args, **kwargs)


def one_row(queryset: QuerySet, method: str, fields: tuple[Any, ...] | None) -> QuerySet | None:
    """Order and slice one private clone, deferring version-dependent cases."""
    if not standard_queryset(queryset) or not getattr(queryset, "_cloning_enabled", True):
        return None
    if fields is not None:
        # Let Django validate a slice and resolve Meta.get_latest_by.
        if not fields or queryset.query.is_sliced or QuerySet.filter is not _FILTER:
            return None
        built = queryset.reverse() if method == "latest" else queryset._chain()
        built.query.set_limits(high=1)
        built.query.clear_ordering(force=True)
        built.query.add_ordering(*fields)
        return built
    if queryset.ordered:
        built = queryset._chain() if method == "first" else queryset.reverse()
    elif queryset.query.default_ordering and QuerySet.order_by in (_ORDER_BY, _orm_native.order_rows):
        queryset._check_ordering_first_last_queryset_aggregation(method=method)
        built = queryset.order_by("pk" if method == "first" else "-pk")
    else:
        # Explicitly cleared ordering has different semantics on Django 6.1.
        return None
    built.query.set_limits(high=1)
    return built
