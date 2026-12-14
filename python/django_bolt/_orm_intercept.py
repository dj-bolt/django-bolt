"""Route Django compiler I/O back to the async caller, independent of the ORM entry point.

The loop can compile and execute an ordinary Django statement together.
A synchronous helper keeps its own stack, routers, overrides and signals.
Custom compiler hooks and raw cursors stay on the original thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from asyncio.events import _get_running_loop
from contextlib import AbstractContextManager, ExitStack
from copy import copy
from functools import wraps
from itertools import islice
from typing import Any

from asgiref.sync import SyncToAsync, async_to_sync
from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.backends.postgresql.compiler import (
    SQLAggregateCompiler,
    SQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler,
    SQLUpdateCompiler,
)
from django.db.backends.utils import CursorDebugWrapper, CursorWrapper
from django.db.models.sql.compiler import SQLCompiler as BaseCompiler
from django.db.models.sql.compiler import SQLInsertCompiler as BaseInsertCompiler
from django.db.models.sql.constants import CURSOR, MULTI
from django.utils.functional import cached_property

from . import _orm_direct, _orm_runtime, _orm_transaction, async_orm, concurrency
from ._orm_eligibility import can_bind, can_compile
from ._worker_loop import WorkerLoop


class _Call:
    __slots__ = ("loop",)

    def __init__(self, loop: asyncio.AbstractEventLoop | None):
        self.loop = loop


_call: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("bolt_orm_caller", default=None)
_django_call = SyncToAsync.__call__
_writes = False
_PENDING = object()


@wraps(_django_call)
async def _handoff(self, *args, **kwargs):
    # Check affinity before asgiref changes threads. In particular an
    # async_to_sync caller owns its connection, even in autocommit.
    loop = None
    if async_orm.enabled and self._thread_sensitive and concurrency._atomic.get() is None:
        loop = async_orm._loop_for_reads(check_affinity=False)
    owner = None
    if loop is not None:
        if type(loop) is not WorkerLoop:
            owner = _orm_runtime.affinity(SyncToAsync.thread_sensitive_context.get(None))
        if (
            type(self) is SyncToAsync
            and self.context is None
            and (owner is None or not owner.active)
            and not _orm_transaction._in_fallback.get()
            and not SyncToAsync.deadlock_context.get(False)
            and _call.get() is None
        ):
            result = await _orm_direct.direct(self.func, args, kwargs, writes=_writes)
            if result is not _orm_direct.MISS:
                return result
    if loop is None and _call.get() is None:
        return await _django_call(self, *args, **kwargs)
    call = _Call(loop)
    token = _call.set(call)
    try:
        if owner is not None:
            owner.pending.add(call)
            try:
                return await _django_call(_orm_runtime.TrackedCall(self, owner), *args, **kwargs)
            finally:
                owner.pending.remove(call)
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
        and getattr(db.Database, "AsyncClientCursor", None) is not None
        and db is connections[db.alias]
        and not db.in_atomic_block
        and not db.needs_rollback
        and (db.connection is None or db.autocommit)
        and all(wrapper is _orm_runtime._guard_sql for wrapper in db.execute_wrappers)
        and concurrency._atomic.get() is None
    )


def _ordinary_backend(db):
    # Each thread has its own backend objects. A feature override can
    # change the SQL, even with the same database alias.
    for part in (db.features, db.ops):
        for name, value in vars(part).items():
            if name in ("connection", "_cache"):
                continue
            default = getattr(type(part), name, None)
            if value is not default and type(default) is not cached_property:
                return False
    return True


def _compile(compiler, pool, wrapper):
    # Django uses this compiler's select metadata to build rows later.
    # Only borrow the loop's wrapper for the synchronous part. Restore
    # the thread's wrapper before any await, even on EmptyResultSet.
    original = compiler.connection
    compiler.connection = wrapper
    try:
        if type(compiler) is SQLCompiler:
            try:
                return pool.select_cache.compile(compiler)
            except EmptyResultSet:
                # A cached predicate can prove the query empty before
                # Django prepares the columns. Its iterables need them.
                if compiler.select is None:
                    compiler.setup_query()
                raise
        return compiler.as_sql()
    finally:
        compiler.connection = original


def _run(compiler, write, statement=None):
    db = compiler.connection
    if not db.queries_logged:
        return _sync_dispatch(compiler, write, statement)
    # Start Django's timer when the loop sends the query. Finish it on
    # the worker, where Django can render bound values on its own cursor.
    with ExitStack() as log:
        debug = None

        def record(cursor, sql, params):
            nonlocal debug
            if debug is None:
                debug = CursorDebugWrapper(cursor, db)
                log.enter_context(debug.debug_sql(sql, params, use_last_executed_query=True))
            else:
                # A stale connection can fail before send. Count the logical query once.
                debug.cursor = cursor

        compiled, result = _sync_dispatch(compiler, write, statement, record)
        if debug is not None and result is None and not write:
            # The pool rejected a replacement connection after a stale
            # link failed before send. Keep the original query timer.
            with db.cursor() as cursor:
                debug.cursor = cursor.cursor
                CursorWrapper.execute(cursor, *(statement or compiled))
                result = cursor.fetchall()
        return compiled, result


async def _dispatch(compiler, write, statement, record=None):
    """Return the compiled SQL and the result of at most one statement.

    A None result lets the thread run the statement before any send.
    _PENDING means Django must still dispatch each individual statement.
    """
    # Use asgiref's return path for cancellation and nested thread-sensitive
    # work. It installs a CurrentThreadExecutor, so check affinity at entry.
    loop = asyncio.get_running_loop()
    call = _call.get()
    if not async_orm.enabled or call is None or call.loop is not loop:
        return None, None
    alias = compiler.connection.alias
    pool = async_orm._pool_of(loop, alias)
    if pool is None or (pool.pg_version is None and pool.preparing.locked()):
        return None, None
    wrapper = connections[alias]
    if wrapper.connection is not None and not wrapper.autocommit:
        return None, None
    # A sync worker can hold the last executor slot that an opener needs.
    scope = _call.set(None)
    token = async_orm._no_slot_wait.set(True)
    compiled = None
    try:
        if not await async_orm._prepare(pool, wrapper) or pool.pg_version is None:
            return None, None
        if statement is None:
            compiled = _compile(compiler, pool, wrapper)
            if type(compiler) is SQLInsertCompiler:
                if len(compiled) != 1:
                    return compiled, _PENDING
                statement = compiled[0]
            else:
                statement = compiled
            if not statement[0]:
                return compiled, None
        if record is not None:
            # Keep capture local to this statement and its calling thread.
            wrapper = copy(wrapper)
            wrapper.force_debug_cursor = True
            wrapper._bolt_record_query = record
        if write:
            execute = pool.insert if getattr(compiler, "returning_fields", None) else pool.command
        else:
            execute = pool.fetch
        return compiled, await execute(wrapper, *statement)
    except async_orm._OnThread:
        return compiled, None
    finally:
        async_orm._no_slot_wait.reset(token)
        _call.reset(scope)


# asgiref resolves the calling loop on each invocation.
_sync_dispatch = async_to_sync(_dispatch)


class _Cursor(AbstractContextManager):
    """Only the buffered cursor protocol consumed by Django's SQL compilers."""

    __slots__ = ("bridge", "count", "local", "rows")

    def __init__(self, bridge):
        self.bridge = bridge
        self.local = None

    def execute(self, sql, params):
        bridge = self.bridge
        db = bridge.compiler.connection
        result = bridge.result
        if result is _PENDING:
            # A custom expression compiled on the thread, or Django
            # produced multiple statements for one insert.
            result = None
            if self.local is None and _eligible(db) and type(sql) is str and can_bind(params, db.Database):
                _, result = _run(bridge.compiler, bridge.write, (sql, params))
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
    __slots__ = ("compiler", "result", "write")

    def __init__(self, compiler, write):
        self.compiler = compiler
        self.write = write
        self.result = _PENDING

    def __getattr__(self, name):
        return getattr(self.compiler.connection, name)

    def cursor(self):
        return _Cursor(self)


class _Execution:
    """Give execute_sql a private cursor without replacing Django's cursor factory.

    Django sets returning_fields before compiling writes. It also
    reads the same metadata and applies its converters afterwards.
    """

    __slots__ = ("compiler", "connection")

    def __init__(self, compiler, write):
        self.compiler = compiler
        self.connection = _Connection(compiler, write)

    def __getattr__(self, name):
        return getattr(self.compiler, name)

    def as_sql(self):
        # Django asks for the cursor before as_sql() for inserts and
        # afterwards for selects. Both read the result from this bridge.
        compiler = self.compiler
        if _ordinary_backend(compiler.connection) and can_compile(compiler):
            compiled, self.connection.result = _run(compiler, self.connection.write)
            if compiled is not None:
                return compiled
        return compiler.as_sql()

    @property
    def returning_fields(self):
        return self.compiler.returning_fields

    @returning_fields.setter
    def returning_fields(self, fields):
        self.compiler.returning_fields = fields


def _intercept(original):
    @wraps(original)
    def execute(compiler, *args, **kwargs):
        if (
            _call.get() is not None
            and _eligible(compiler.connection)
            and compiler.using in (None, compiler.connection.alias)
        ):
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
    if enabled:
        _orm_direct.configure()
    for cls, name, original, replacement in _hooks:
        current = vars(cls)[name]
        if enabled and current is original:
            setattr(cls, name, replacement)
        elif not enabled and current is replacement:
            setattr(cls, name, original)
