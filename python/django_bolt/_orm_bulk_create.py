"""PostgreSQL bulk inserts, including conflict handling and mixed primary keys."""

from __future__ import annotations

from typing import Any, NamedTuple

import django
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DatabaseError, NotSupportedError, connections
from django.db.models import QuerySet
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery
from django.utils.functional import partition

from . import _orm_transaction, _orm_writes
from ._orm_queryset import standard_queryset


class _Group(NamedTuple):
    items: list
    explicit: bool
    compiler: Any
    statements: list


def _options(qs: QuerySet, ignore: bool, update: bool, updates: Any, unique: Any) -> dict:
    opts = qs.model._meta
    if unique:
        unique = [opts.get_field(opts.pk.name if name == "pk" else name) for name in unique]
    if updates:
        updates = [opts.get_field(name) for name in updates]
    conflict = qs._check_bulk_create_options(ignore, update, updates, unique)
    return {"on_conflict": conflict, "update_fields": updates, "unique_fields": unique}


def _compile(
    qs: QuerySet, fields: list, items: list, batch_size: int | None, wrapper: Any, options: dict
) -> list[_Group] | None:
    prepared = qs._prepare_for_bulk_create(items)
    if prepared is None:  # Django 5.2 partitions objects in bulk_create().
        implicit, explicit = partition(lambda obj: obj._is_pk_set(), items)
    else:
        explicit, implicit = prepared
    pk = qs.model._meta.pk
    returning = None if options.get("on_conflict") == OnConflict.IGNORE else [pk]
    groups = []
    for group, has_pk in ((explicit, True), (implicit, False)):
        if not group:
            continue
        columns = fields if has_pk else [f for f in fields if f is not pk]
        limit = max(wrapper.ops.bulk_batch_size(columns, group), 1)
        size = min(batch_size, limit) if batch_size else limit
        statements = []
        for start in range(0, len(group), size):
            query = InsertQuery(qs.model, **options)
            query.insert_values(columns, group if size >= len(group) else group[start : start + size])
            compiler = query.get_compiler(using=wrapper.alias)
            compiler.returning_fields = returning
            batch = compiler.as_sql()
            if len(batch) != 1:
                return None
            statements.append(batch[0])
        groups.append(_Group(group, has_pk, compiler, statements))
    return groups


def _apply(group: _Group, rows: list, alias: str) -> None:
    compiler = group.compiler
    if compiler.returning_fields:
        if len(rows) != len(group.items):
            raise DatabaseError("INSERT RETURNING did not return one row per object.")
        # Django 6.1 started honoring the returned key for explicit keys too,
        # e.g. an upsert targeting a different unique column.
        if not group.explicit or django.VERSION >= (6, 1):
            opts = compiler.query.model._meta
            converters = compiler.get_converters([opts.pk.get_col(opts.db_table)])
            if converters:
                rows = compiler.apply_converters(rows, converters)
            for obj, (key,) in zip(group.items, rows, strict=True):
                obj.pk = key
    elif not group.explicit:
        # ON CONFLICT DO NOTHING doesn't identify which objects were inserted.
        return
    for obj in group.items:
        obj._state.adding = False
        obj._state.db = alias


async def _insert_batches(alias: str, groups: list[_Group]) -> bool:
    entered = False
    try:
        async with _orm_transaction.write_transaction(alias) as tx:
            entered = True
            for group in groups:
                returning = bool(group.compiler.returning_fields)
                batches = await tx._batch(group.statements, rows=returning)
                rows = [row for batch in batches for row in batch] if returning else []
                # Django marks explicit keys saved before attempting the
                # implicit group, even if that second group rolls back.
                _apply(group, rows, alias)
    except NotSupportedError:
        if entered:
            raise  # Never replay a write, even on a failed COMMIT.
        return False
    return True


async def abulk_create(
    self: QuerySet,
    objs: Any,
    batch_size: int | None = None,
    ignore_conflicts: bool = False,
    update_conflicts: bool = False,
    update_fields: Any = None,
    unique_fields: Any = None,
) -> list:
    """Compile all batches before sending the first INSERT and share one transaction."""

    async def fallback() -> list:
        return await _orm_transaction.fallback(
            _orm_writes._abulk_create,
            self,
            objs,
            batch_size,
            ignore_conflicts,
            update_conflicts,
            update_fields,
            unique_fields,
        )

    if (
        not standard_queryset(self)
        or type(self).bulk_create is not _orm_writes._bulk_create
        or type(objs) not in (list, tuple)
        or (batch_size is not None and type(batch_size) is not int)
        or (update_fields is not None and type(update_fields) not in (list, tuple))
        or (unique_fields is not None and type(unique_fields) not in (list, tuple))
        or self.model._meta.parents
    ):
        return await fallback()
    if batch_size is not None and batch_size <= 0:
        raise ValueError("Batch size must be a positive integer.")
    if not objs:
        return objs
    items = list(objs)
    try:
        options = {}
        if ignore_conflicts or update_conflicts or unique_fields or update_fields:
            options = _options(self, ignore_conflicts, update_conflicts, update_fields, unique_fields)
        fields = _orm_writes._insert_fields(self, items, keep_pk=True)
    except SynchronousOnlyOperation:
        return await fallback()
    if not fields:
        return await fallback()
    pool = await _orm_writes._writer(self)
    if pool is None:
        return await fallback()
    wrapper = connections[pool.alias]
    if not wrapper.features.can_return_rows_from_bulk_insert:
        return await fallback()
    try:
        groups = _compile(self, fields, items, batch_size, wrapper, options)
    except SynchronousOnlyOperation:
        groups = None
    if not groups:
        return await fallback()
    group = groups[0]
    if len(groups) == 1 and len(group.statements) == 1:
        if group.compiler.returning_fields:
            rows = await pool.insert(wrapper, *group.statements[0])
            if rows is None:
                return await fallback()
        else:
            if await pool.command(wrapper, *group.statements[0]) is None:
                return await fallback()
            rows = []
        _apply(group, rows, pool.alias)
    elif not await _insert_batches(pool.alias, groups):
        # Acquisition refused the slot before the first INSERT was sent.
        return await fallback()
    return items


abulk_create.alters_data = True
