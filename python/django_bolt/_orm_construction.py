"""Construct private QuerySets for single-row reads using Django's query APIs."""

from __future__ import annotations

from inspect import getattr_static
from typing import Any

from django.db.models import QuerySet
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from . import _core, _orm_native, _orm_root
from ._orm_eligibility import _LOOKUPS, _SQL, ordinary_options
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
        *django_hooks(
            (QuerySet,), ("_clone", "_not_support_combined_queries", "_filter_or_exclude", "_filter_or_exclude_inplace")
        ).values(),
    )
)


def standard_clone(queryset: QuerySet) -> bool:
    return (
        (_orm_native._active if _orm_native.enabled else _DJANGO).unchanged()
        and standard_queryset(queryset)
        and not queryset._defer_next_filter
        and getattr(queryset, "_cloning_enabled", True)
    )


def filter_source(queryset: QuerySet) -> Query | None:
    """Check all hooks that a direct filter on a private clone would skip."""
    if standard_clone(queryset) and _orm_root.standard_filter():
        source = queryset.query
        if ordinary_options(queryset.model._meta) and _orm_root.ordinary_filter_target(source):
            return source
    return None


def filter_for_read(queryset: QuerySet, /, *args: Any, **kwargs: Any) -> QuerySet:
    """Avoid building Q trees and promoting joins for a single local equality."""
    if not args and len(kwargs) == 1 and (source := filter_source(queryset)) is not None:
        key, value = next(iter(kwargs.items()))
        opts = queryset.model._meta
        field = opts._forward_fields_map.get(opts.pk.name if key == "pk" else key)
        if (
            not source.is_sliced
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


_ABSENT = object()


def can_fold_clone(queryset: QuerySet) -> bool:
    """Check that skipping or retrying Query.clone() cannot rerun a predicate hook."""
    if not _SQL[WhereNode].unchanged():
        return False
    pending = [queryset.query]
    seen = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if type(node) is not Query and type(node) is not WhereNode:
            return False
        data = vars(node)
        if "clone" in data:
            return False
        if type(node) is Query:
            if type(parts := data.get("combined_queries", ())) is not tuple:
                return False
            pending.extend(parts)
            pending.append(data.get("where"))
            continue
        if type(children := data.get("children")) is not list:
            return False
        for child in children:
            cls = type(child)
            if cls is WhereNode:
                pending.append(child)
            elif type(cls) is type and cls in _LOOKUPS and (guard := _SQL.get(cls)) is not None and guard.unchanged():
                if "clone" in vars(child):
                    return False
            elif (
                getattr_static(child, "clone", _ABSENT) is not _ABSENT
                or getattr_static(child, "__getattr__", _ABSENT) is not _ABSENT
                or getattr_static(child, "__getattribute__", None) is not object.__getattribute__
            ):
                return False
    return True


def one_row(queryset: QuerySet, method: str, fields: tuple[Any, ...] | None) -> QuerySet | None:
    """Order and slice one private clone, deferring version-dependent cases."""
    if (
        not standard_queryset(queryset)
        or not getattr(queryset, "_cloning_enabled", True)
        or not can_fold_clone(queryset)
    ):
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
