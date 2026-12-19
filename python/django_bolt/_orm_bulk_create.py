"""PostgreSQL bulk inserts, including conflict handling and mixed primary keys."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import django
from django.core.exceptions import FieldError, SynchronousOnlyOperation, ValidationError
from django.db import NotSupportedError
from django.db.models import QuerySet
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery
from django.utils.functional import partition

from . import _orm_native_writes, _orm_resolved, _orm_save, _orm_transaction, _orm_writes
from ._orm_eligibility import can_bind
from ._orm_queryset import standard_queryset


@dataclass(slots=True)
class _Group:
    items: list
    explicit: bool
    columns: list
    size: int
    options: dict
    wrapper: Any
    returning_fields: list | None = None
    compiler: Any = None
    statements: list | None = None
    error: Exception | None = None

    @property
    def conflict(self):
        return self.options.get("on_conflict")

    @property
    def returning(self):
        return self.conflict is not OnConflict.IGNORE

    @property
    def last_single(self):
        return self.size == 1 or len(self.items) % self.size == 1

    def batches(self):
        if self.size >= len(self.items):
            yield self.items
        else:
            for start in range(0, len(self.items), self.size):
                yield self.items[start : start + self.size]

    def compile(self, objects):
        model = type(self.items[0])
        if self.returning_fields is None:
            statement = _orm_native_writes.compile_insert(model, self.columns, objects, self.wrapper, self.options)
            if statement is not None:
                return statement
        query = InsertQuery(model, **self.options)
        query.insert_values(self.columns, objects)
        self.compiler = query.get_compiler(using=self.wrapper.alias)
        self.compiler.returning_fields = (self.returning_fields or [model._meta.pk]) if self.returning else None
        leased = _orm_transaction.active_atomic() is not None
        if self.returning_fields is not None:
            # A batch may mix DEFAULT, explicit overrides, and SQL expressions.
            batch = _orm_resolved.compile_statement(self.compiler, in_transaction=leased)
        else:
            batch = _orm_resolved.render(self.compiler, in_transaction=leased)
        return batch[0] if batch and len(batch) == 1 else None


def _fields(qs: QuerySet, items: list) -> list | None:
    returning = _orm_save._insert_returning(qs.model)
    if returning is None:
        return None
    return _orm_writes._insert_fields(qs, items, keep_pk=True, allow_db_defaults=len(returning) > 1)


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
    if not _orm_writes._safe_rows(items, fields, insert=True):
        return None
    prepared = qs._prepare_for_bulk_create(items)
    if prepared is None:  # Django 5.2 partitions objects in bulk_create().
        implicit, explicit = partition(lambda obj: obj._is_pk_set(), items)
    else:
        explicit, implicit = prepared
    pk = qs.model._meta.pk
    returning = qs.model._meta.db_returning_fields
    returning_fields = list(returning) if len(returning) > 1 else None
    groups = []
    for group, has_pk in ((explicit, True), (implicit, False)):
        if not group:
            continue
        columns = fields if has_pk else [f for f in fields if f is not pk]
        limit = max(wrapper.ops.bulk_batch_size(columns, group), 1)
        size = min(batch_size, limit) if batch_size else limit
        groups.append(_Group(group, has_pk, columns, size, options, wrapper, returning_fields))
    if not groups:
        return None
    multiple = len(groups) > 1 or groups[0].size < len(items)
    if multiple and any(getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False) for f in fields):
        # A timestamp is assigned by pre_save(). Don't touch later objects
        # until PostgreSQL accepts the preceding batch. All inputs have
        # already been checked before taking the lease.
        return groups
    for group in groups:
        group.statements = []
        for objects in group.batches():
            try:
                statement = group.compile(objects)
            except (ValueError, TypeError, OverflowError, ValidationError, FieldError) as error:
                if group is groups[0] and not group.statements:
                    raise
                group.error = error
                return groups
            if statement is None:
                return None
            group.statements.append(statement)
    return groups


def _apply(group: _Group, rows: list, alias: str) -> None:
    compiler = group.compiler
    if group.returning:
        # Triggers can suppress rows. Django checks the count only for
        # generated keys on an ordinary INSERT.
        if not group.explicit and group.conflict is None:
            assert len(rows) == len(group.items)
        rows = _orm_native_writes.returning_rows(type(group.items[0]), group.wrapper, rows, compiler)
        assign_key = not group.explicit or django.VERSION >= (6, 1)
        for obj, values in zip(group.items, rows, strict=False):
            if group.returning_fields is not None:
                # Django 6.1 also refreshes an explicit key after ON CONFLICT.
                for field, value in zip(group.returning_fields, values, strict=False):
                    if assign_key or field is not obj._meta.pk:
                        setattr(obj, field.attname, value)
            else:
                (key,) = values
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


async def _insert_batches(qs: QuerySet, alias: str, groups: list[_Group]) -> bool:
    # A later batch can need a synchronous encoder. Check all parameters
    # before taking the lease or sending any of the statements.
    database = groups[0].wrapper.Database
    if any(not can_bind(params, database) for group in groups for _, params in group.statements or ()):
        return False
    entered = False
    # Since Django 6.0 a single group commits its batches before it
    # applies the returned keys. Mixed groups share the outer transaction.
    apply_after = django.VERSION >= (6, 0) and len(groups) == 1
    try:
        async with _orm_transaction.write_transaction(alias) as tx:
            entered = True
            # Connection receivers can replace input hooks or converters after
            # a batch was compiled. Deferred batches check these before each INSERT.
            first = groups[0]
            if (
                first.returning_fields is not None
                and first.statements is not None
                and (not _orm_writes._safe_backend(first.wrapper) or not _fields(qs, first.items))
            ):
                return False
            for group in groups:
                returning = group.returning
                if group.statements is None:
                    batches = []
                    for index, objects in enumerate(group.batches()):
                        # Opening a lease or awaiting an earlier batch can change save hooks.
                        if (
                            not _orm_writes._safe_backend(group.wrapper)
                            or not _fields(qs, objects)
                            or not _orm_writes._safe_rows(objects, group.columns, insert=True)
                        ):
                            if group is groups[0] and index == 0:
                                return False
                            raise NotSupportedError("A later batch requires Django's synchronous save path.")
                        statement = group.compile(objects)
                        if statement is None or not can_bind(statement[1], database):
                            raise NotSupportedError("The INSERT requires synchronous binding.")
                        batches.extend(await tx._batch([statement], rows=returning))
                else:
                    batches = await tx._batch(group.statements, rows=returning) if group.statements else []
                    # A server error in the prefix must win. Otherwise this
                    # batch's preparation error rolls back the same lease.
                    if group.error is not None:
                        raise group.error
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
    """Share one transaction across all batches, keeping Django's preparation order."""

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
        or type(ignore_conflicts) is not bool
        or type(update_conflicts) is not bool
        or (batch_size is not None and type(batch_size) is not int)
        or (update_fields is not None and type(update_fields) not in (list, tuple))
        or (unique_fields is not None and type(unique_fields) not in (list, tuple))
        or (update_fields and any(type(name) is not str for name in update_fields))
        or (unique_fields and any(type(name) is not str for name in unique_fields))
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
        fields = _fields(self, items)
    except SynchronousOnlyOperation:
        return await fallback()
    if not fields:
        return await fallback()
    db, recheck, _ = await _orm_writes._insert_writer(self)
    if db is None:
        return await fallback()
    if recheck:
        fields = _fields(self, items)
        if not fields:
            return await fallback()
    pool, wrapper = db
    if not wrapper.features.can_return_rows_from_bulk_insert:
        return await fallback()
    try:
        groups = _compile(self, fields, items, batch_size, wrapper, options)
    except SynchronousOnlyOperation:
        if _orm_writes._owns_adapters(wrapper):
            raise
        groups = None
    if not groups:
        return await fallback()
    group = groups[0]
    # Django 5.2 rolls back even a single INSERT if processing the keys fails.
    direct = django.VERSION >= (6, 0) or not group.returning
    if direct and len(groups) == 1 and group.size >= len(group.items):
        assert group.statements is not None
        if group.returning:
            rows = await pool.insert(wrapper, *group.statements[0])
            if rows is None:
                _orm_writes._check_prepared_retry(wrapper)
                return await fallback()
        else:
            if await pool.command(wrapper, *group.statements[0]) is None:
                _orm_writes._check_prepared_retry(wrapper)
                return await fallback()
            rows = []
        _apply(group, rows, pool.alias)
    elif not await _insert_batches(self, pool.alias, groups):
        # Binding or acquisition failed before the first INSERT was sent.
        if group.statements:
            _orm_writes._check_prepared_retry(wrapper)
        return await fallback()
    return items


abulk_create.alters_data = True
