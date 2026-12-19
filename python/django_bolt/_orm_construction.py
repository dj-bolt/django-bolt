"""Construct private QuerySets for single-row reads using Django's query APIs."""

from __future__ import annotations

from typing import Any

from django.db.models import QuerySet

from . import _core, _orm_native, _orm_root
from ._orm_eligibility import ordinary_options
from ._orm_hooks import Q_HOOKS, django_hooks
from ._orm_queryset import add_local_lookup, standard_queryset

_FILTER = QuerySet.filter
_ORDER_BY = QuerySet.order_by


# When native builders are off, the same read shortcut can run with
# Django's original QuerySet methods. Neither case permits application hooks.
_DJANGO = _core._OrmGuard(
    (
        *_orm_native._BASE,
        *Q_HOOKS,
        *_orm_root.CHAIN_HOOKS,
        *django_hooks((QuerySet,), ("_clone", "_not_support_combined_queries", "_filter_or_exclude")).values(),
    )
)


def filter_for_read(queryset: QuerySet, /, *args: Any, **kwargs: Any) -> QuerySet:
    """Avoid building Q trees and promoting joins for a single local equality."""
    if (
        not args
        and len(kwargs) == 1
        and (_orm_native._active if _orm_native.enabled else _DJANGO).unchanged()
        and _orm_root.standard_filter()
        and standard_queryset(queryset)
        and not queryset._defer_next_filter
        and getattr(queryset, "_cloning_enabled", True)
    ):
        key, value = next(iter(kwargs.items()))
        source = queryset.query
        opts = queryset.model._meta
        if not ordinary_options(opts):
            return queryset.filter(*args, **kwargs)
        field = opts._forward_fields_map.get(opts.pk.name if key == "pk" else key)
        if (
            _orm_root.ordinary_filter_target(source)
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
