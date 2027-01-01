"""Database reads for async handlers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, LiteralString

from asgiref.sync import sync_to_async
from django.db import DEFAULT_DB_ALIAS, connections

from . import async_orm

type _Params = Sequence[Any] | Mapping[str, Any] | None


@sync_to_async(thread_sensitive=True)
def _fetch_on_thread(using: str, sql: str, params: _Params) -> list[tuple[Any, ...]]:
    with connections[using].cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        if rows and isinstance(rows[0], Mapping):
            names = [column[0] for column in cursor.description]
            if len(set(names)) != len(names):
                raise ValueError("A mapping cursor needs a distinct name for each column.")
            return [tuple(row[name] for name in names) for row in rows]
        return [tuple(row) for row in rows]


async def fetch_all(
    sql: LiteralString, params: _Params = None, *, using: str = DEFAULT_DB_ALIAS
) -> list[tuple[Any, ...]]:
    """Run one trusted, read-only SQL statement and return its rows as tuples.

    Supply values separately in ``params``. The caller must ensure that the query
    has no side effects. This function does not parse SQL or enforce database permissions.
    Use a Django transaction on a thread for writes and reads that need locks.
    """
    # Some drivers accept named parameters only in a dict.
    if params is not None and type(params) not in (list, tuple, dict) and isinstance(params, Mapping):
        params = dict(params)
    if async_orm.enabled:
        rows = await async_orm.fetch(using, sql, params)
        if rows is not None:
            return rows
    return await _fetch_on_thread(using, sql, params)
