"""Reusable primary-key reads for fixed projections."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from asgiref.sync import sync_to_async
from django.core.exceptions import SynchronousOnlyOperation
from django.db import DEFAULT_DB_ALIAS, connections, models
from django.db.models.lookups import Exact, IntegerFieldExact

from . import async_orm
from .concurrency import run_in_orm_executor


def primary_key_reader(
    model: type[models.Model], *fields: str, using: str = DEFAULT_DB_ALIAS
) -> Callable[[Any], Awaitable[tuple[Any, ...] | None]]:
    """Return a reader that gives one tuple or None for a missing key.

    Use a fixed model, database and list of local columns. Do not use this
    reader when a request changes the model, schema or field lookups.
    """
    if not fields:
        raise ValueError("Give at least one field.")
    pk = model._meta.pk
    local = {field.attname: field for field in model._meta.local_concrete_fields}
    supported = (
        type(model._default_manager) is models.Manager
        and type(pk) in (models.AutoField, models.BigAutoField, models.SmallAutoField, models.UUIDField)
        and all(name in local and type(local[name]).__module__ == "django.db.models.fields" for name in fields)
        and len(set(fields)) == len(fields)
    )
    key_type = UUID if type(pk) is models.UUIDField else int
    lookup = Exact if key_type is UUID else IntegerFieldExact
    sql = None

    def projection():
        return model._default_manager.using(using).values_list(*fields)

    def lookup_on_thread(key: Any):
        return projection().get(pk=key)

    async def read(key: Any) -> tuple[Any, ...] | None:
        nonlocal sql
        query = None
        if supported and async_orm.enabled and type(key) is key_type and pk.get_lookup("exact") is lookup:
            if sql is None and async_orm.can_run_on_loop():
                query = projection()
                database = async_orm._row_database(query)
                if database is not None:
                    # Retain only SQL. Inherited tables can have duplicate keys.
                    sample = UUID(int=1) if key_type is UUID else 1
                    template = query.filter(pk=sample).order_by()[:2]
                    compiler = template.query.get_compiler(using)
                    statement = await async_orm._compiled(database.pool, compiler)
                    if (
                        statement
                        and statement[1] == (sample,)
                        and not compiler.get_converters([column[0] for column in compiler.select])
                    ):
                        sql = statement[0]
            if sql is not None:
                wrapper = connections[using]
                if key_type is UUID or _in_range(wrapper, pk, key):
                    rows = await async_orm.fetch(using, sql, (key,))
                    if rows is not None:
                        if len(rows) > 1:
                            raise model.MultipleObjectsReturned(
                                f"Multiple {model._meta.object_name} rows match the key."
                            )
                        return rows[0] if rows else None
        try:
            if query is None:
                try:
                    query = projection()
                except SynchronousOnlyOperation:
                    # A custom manager can query before it returns a QuerySet.
                    if async_orm.can_run_on_loop():
                        return await run_in_orm_executor(lookup_on_thread, key)
                    return await sync_to_async(lookup_on_thread, thread_sensitive=True)(key)
            return await query.aget(pk=key)
        except model.DoesNotExist:
            return None

    return read


def _in_range(wrapper: Any, field: models.Field, key: int) -> bool:
    low, high = wrapper.ops.integer_field_range(field.get_internal_type())
    return low <= key <= high
