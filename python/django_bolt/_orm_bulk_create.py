"""PostgreSQL bulk inserts, including conflict handling and mixed primary keys."""

from __future__ import annotations

from typing import Any, NamedTuple

import django
from django.core.exceptions import SynchronousOnlyOperation
from django.db import NotSupportedError, connections
from django.db.models import QuerySet
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery
from django.utils.functional import partition

from . import _orm_native_writes, _orm_transaction, _orm_writes
from ._orm_eligibility import can_bind
from ._orm_queryset import standard_queryset


class _Group(NamedTuple):
    items: list
    explicit: bool
    compiler: Any
    statements: list
    conflict: OnConflict | None
    last_single: bool

    @property
    def returning(self):
        return self.conflict is not OnConflict.IGNORE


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
        compiler = None
        for start in range(0, len(group), size):
            objects = group if size >= len(group) else group[start : start + size]
            statement = _orm_native_writes.compile_insert(qs.model, columns, objects, wrapper, options)
            if statement is None:
                query = InsertQuery(qs.model, **options)
                query.insert_values(columns, objects)
                compiler = query.get_compiler(using=wrapper.alias)
                compiler.returning_fields = returning
                batch = compiler.as_sql()
                if len(batch) != 1:
                    return None
                statement = batch[0]
            statements.append(statement)
        groups.append(_Group(group, has_pk, compiler, statements, options.get("on_conflict"), len(objects) == 1))
    return groups


def _apply(group: _Group, rows: list, alias: str) -> None:
    compiler = group.compiler
    if group.returning:
        # Triggers can suppress rows. Django checks the count only for
        # generated keys on an ordinary INSERT.
        if not group.explicit and group.conflict is None:
            assert len(rows) == len(group.items)
        if compiler is None:
            model = type(group.items[0])
            if not _orm_native_writes.plain_returning(model, connections[alias]):
                compiler = InsertQuery(model).get_compiler(using=alias)
        if compiler is not None:
            opts = compiler.query.model._meta
            converters = compiler.get_converters([opts.pk.get_col(opts.db_table)])
            if converters:
                rows = compiler.apply_converters(rows, converters)
        assign_key = not group.explicit or django.VERSION >= (6, 1)
        for obj, (key,) in zip(group.items, rows, strict=False):
            if assign_key:
                obj.pk = key
            if not group.explicit:
                obj._state.adding = False
                obj._state.db = alias
    if group.explicit:
        # Django marks all objects with explicit keys saved, even for DO NOTHING.
        for obj in group.items:
            obj._state.adding = False
            obj._state.db = alias


def _returned(group: _Group, batches: list) -> list:
    # Django 5.2 calls fetchone() for a single object. A suppressed
    # INSERT then contributes None, which fails when Django unpacks it.
    if django.VERSION < (6, 0) and group.last_single:
        if len(batches) == len(group.items):
            return [batch[0] if batch else None for batch in batches]
        if not batches[-1]:
            batches[-1] = [None]
    return [row for batch in batches for row in batch]


async def _insert_batches(alias: str, groups: list[_Group]) -> bool:
    # A later batch can need a synchronous encoder. Check all parameters
    # before taking the lease or sending any of the statements.
    database = connections[alias].Database
    if any(not can_bind(params, database) for group in groups for _, params in group.statements):
        return False
    entered = False
    # Since Django 6.0 a single group commits its batches before it
    # applies the returned keys. Mixed groups share the outer transaction.
    apply_after = django.VERSION >= (6, 0) and len(groups) == 1
    try:
        async with _orm_transaction.write_transaction(alias) as tx:
            entered = True
            for group in groups:
                returning = group.returning
                batches = await tx._batch(group.statements, rows=returning)
                rows = _returned(group, batches) if returning else []
                # Django marks explicit keys saved before attempting the
                # implicit group, even if that second group rolls back.
                if not apply_after:
                    _apply(group, rows, alias)
    except NotSupportedError:
        if entered:
            raise  # Never replay a write, even on a failed COMMIT.
        return False
    if apply_after:
        _apply(groups[0], rows, alias)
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
    # Django 5.2 rolls back even a single INSERT if processing the keys fails.
    direct = django.VERSION >= (6, 0) or not group.returning
    if direct and len(groups) == 1 and len(group.statements) == 1:
        if group.returning:
            rows = await pool.insert(wrapper, *group.statements[0])
            if rows is None:
                return await fallback()
        else:
            if await pool.command(wrapper, *group.statements[0]) is None:
                return await fallback()
            rows = []
        _apply(group, rows, pool.alias)
    elif not await _insert_batches(pool.alias, groups):
        # Binding or acquisition failed before the first INSERT was sent.
        return await fallback()
    return items


abulk_create.alters_data = True
