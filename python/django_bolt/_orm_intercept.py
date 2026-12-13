"""Route Django compiler I/O back to the async caller, independent of the ORM entry point.

Django and application code keep their synchronous call stack, including
routers, overrides, field hooks, converters and signals. Only a compiler's
own buffered statement can cross back to the loop. Raw cursors (including
those opened by an expression during compilation) always belong to Django.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from asyncio.events import _get_running_loop
from contextlib import AbstractContextManager
from functools import wraps
from itertools import islice
from typing import Any

from asgiref.sync import SyncToAsync, async_to_sync
from django.db import connections
from django.db.backends.postgresql.compiler import (
    SQLAggregateCompiler,
    SQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler,
    SQLUpdateCompiler,
)
from django.db.models.sql.compiler import SQLCompiler as BaseCompiler
from django.db.models.sql.compiler import SQLInsertCompiler as BaseInsertCompiler
from django.db.models.sql.constants import CURSOR, MULTI

from . import _orm_runtime, async_orm, concurrency


class _Call:
    def __init__(self, loop: asyncio.AbstractEventLoop | None):
        self.loop = loop


_call: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("bolt_orm_caller", default=None)
_django_call = SyncToAsync.__call__
_writes = False


@wraps(_django_call)
async def _handoff(self, *args, **kwargs):
    # Check affinity before asgiref changes threads. In particular an
    # async_to_sync caller owns its connection, even in autocommit.
    loop = None
    if (
        async_orm.enabled
        and self._thread_sensitive
        and getattr(self, "context", None) is None
        and concurrency._atomic.get() is None
    ):
        loop = async_orm._loop_for_reads()
    if loop is None and _call.get() is None:
        return await _django_call(self, *args, **kwargs)
    call = _Call(loop)
    token = _call.set(call)
    try:
        return await _django_call(self, *args, **kwargs)
    finally:
        # A cancelled sync function can outlive the awaiting task.
        call.loop = None
        _call.reset(token)


def _eligible(db: Any) -> bool:
    call = _call.get()
    local = SyncToAsync.threadlocal
    return (
        call is not None
        and call.loop is not None
        and call.loop is getattr(local, "main_event_loop", None)
        and getattr(local, "main_event_loop_pid", None) == os.getpid()
        and _get_running_loop() is None
        and type(db).__module__ == async_orm._BACKEND_MODULE
        and db is connections[db.alias]
        and not db.in_atomic_block
        and not db.needs_rollback
        and (db.connection is None or db.autocommit)
        and not db.force_debug_cursor
        and all(wrapper is _orm_runtime._guard_sql for wrapper in db.execute_wrappers)
        and concurrency._atomic.get() is None
    )


async def _dispatch(alias, sql, params, write, returning):
    # Use asgiref's return path for cancellation and nested thread-sensitive
    # work. It installs a CurrentThreadExecutor, so affinity was checked at
    # the initial handoff, not inside this callback.
    loop = asyncio.get_running_loop()
    call = _call.get()
    if not async_orm.enabled or call is None or call.loop is not loop:
        return None
    pool = async_orm._pool_of(loop, alias)
    if pool is None or (pool.pg_version is None and pool.preparing.locked()):
        return None
    wrapper = connections[alias]
    if wrapper.connection is not None and not wrapper.autocommit:
        return None
    # A sync worker may be holding the last executor slot needed for an
    # existing connection opener. Never queue behind it.
    scope = _call.set(None)
    token = async_orm._no_slot_wait.set(True)
    try:
        if not await async_orm._prepare(pool, wrapper) or pool.pg_version is None:
            return None
        if write:
            execute = pool.insert if returning else pool.command
            return await execute(wrapper, sql, params)
        return await pool.fetch(wrapper, sql, params)
    except async_orm._OnThread:
        return None
    finally:
        async_orm._no_slot_wait.reset(token)
        _call.reset(scope)


class _Cursor(AbstractContextManager):
    """Only the buffered cursor protocol consumed by Django's SQL compilers."""

    def __init__(self, compiler, write):
        self.compiler = compiler
        self.write = write
        self.local = None

    def execute(self, sql, params):
        db = self.compiler.connection
        result = None
        if self.local is None and _eligible(db):
            result = async_to_sync(_dispatch)(
                db.alias, sql, params, self.write, bool(getattr(self.compiler, "returning_fields", None))
            )
        if result is None:
            # Declined before send. Use the already compiled statement,
            # never rerun as_sql(), field pre_save() or application code.
            if self.local is None:
                self.local = db.cursor()
            self.local.execute(sql, params)
            return
        if isinstance(result, int):
            self.count = result
        else:
            self.count = len(result)
            self.rows = iter(result)

    @property
    def rowcount(self):
        return self.local.rowcount if self.local is not None else self.count

    def fetchone(self):
        return self.local.fetchone() if self.local is not None else next(self.rows, None)

    def fetchmany(self, size):
        if self.local is not None:
            return self.local.fetchmany(size)
        return list(islice(self.rows, size))

    def fetchall(self):
        return self.local.fetchall() if self.local is not None else list(self.rows)

    def close(self):
        if self.local is not None:
            self.local.close()

    def __exit__(self, *exc):
        self.close()


class _Connection:
    def __init__(self, compiler, write):
        self.compiler = compiler
        self.write = write

    def __getattr__(self, name):
        return getattr(self.compiler.connection, name)

    def cursor(self):
        return _Cursor(self.compiler, self.write)


class _Execution:
    """Give execute_sql a private cursor without mutating any Django object.

    Bound methods (notably as_sql) still see the original compiler and
    connection. Django sets returning_fields before compiling writes.
    """

    def __init__(self, compiler, write):
        self.compiler = compiler
        self.connection = _Connection(compiler, write)

    def __getattr__(self, name):
        return getattr(self.compiler, name)

    @property
    def returning_fields(self):
        return self.compiler.returning_fields

    @returning_fields.setter
    def returning_fields(self, fields):
        self.compiler.returning_fields = fields


def _intercept(original):
    @wraps(original)
    def execute(compiler, *args, **kwargs):
        if _call.get() is not None and _eligible(compiler.connection):
            kind = type(compiler)
            write = kind in (SQLInsertCompiler, SQLDeleteCompiler, SQLUpdateCompiler)
            if (write and _writes) or kind in (SQLCompiler, SQLAggregateCompiler):
                if original is _execute_sql:
                    result = args[0] if args else kwargs.get("result_type", MULTI)
                    chunked = args[1] if len(args) > 1 else kwargs.get("chunked_fetch", False)
                    if chunked or result == CURSOR or compiler.query.select_for_update:
                        return original(compiler, *args, **kwargs)
                compiler = _Execution(compiler, write)
        return original(compiler, *args, **kwargs)

    return execute


_execute_sql = BaseCompiler.execute_sql
_hooks = [(SyncToAsync, "__call__", _django_call, _handoff)]
for _cls, _name in (
    (BaseCompiler, "execute_sql"),
    (BaseInsertCompiler, "execute_sql"),
    (SQLUpdateCompiler, "execute_returning_sql"),
):
    _method = vars(_cls).get(_name)
    # Older Django versions have no execute_returning_sql. If another
    # library owns an entry point, leave it the original compiler object.
    if getattr(_method, "__module__", None) == BaseCompiler.__module__ and not hasattr(_method, "__wrapped__"):
        _hooks.append((_cls, _name, _method, _intercept(_method)))


def configure(enabled: bool, *, writes: bool) -> None:
    global _writes
    _writes = writes
    for cls, name, original, replacement in _hooks:
        current = vars(cls)[name]
        if enabled and current is original:
            setattr(cls, name, replacement)
        elif not enabled and current is replacement:
            setattr(cls, name, original)
