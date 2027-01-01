"""Infer a late ORDER BY alias type only on the Django worker."""

from __future__ import annotations

import asyncio
from copy import copy

from django.core.exceptions import FieldError
from django.db.models.sql.query import Query

from ._orm_eligibility import _ordering, can_compile, safe_value


def worker_query(compiler):
    """Populate Django's cached output fields, then validate the real lookup."""
    if asyncio._get_running_loop() is not None:
        return None
    query = compiler.query
    keys = query.order_by
    if (
        type(keys) not in (tuple, list)
        or not any(type(key) is not str for key in keys)
        or type(query.annotations) is not dict
        or not query.annotations
        or type(query.extra_order_by) not in (tuple, list)
        or query.extra_order_by
        or type(query.combined_queries) is not tuple
    ):
        return None

    # First validate the SELECT without its unresolved ordering. The preview
    # shares annotations, so Django's type cache stays on the original nodes.
    preview = copy(compiler)
    preview.query = copy(query)
    preview.query.order_by = ()
    preview.query.default_ordering = False
    if not can_compile(preview):
        return None

    pending, deferred = [], {}
    for part in (query, *query.combined_queries):
        if type(part) is not Query or not _ordering(
            part.model, keys, pending, set(), part.annotations, part, sql_only=True, deferred=deferred
        ):
            return None
    if not deferred or not safe_value((pending, tuple(deferred.values())), sql_only=True):
        return None
    try:
        for expression in deferred.values():
            _ = expression.output_field
    except FieldError:
        return None

    # This second check includes the actual field's lookup and transform
    # registries. A worker preview never grants permission to the loop.
    return query if can_compile(compiler) else None
