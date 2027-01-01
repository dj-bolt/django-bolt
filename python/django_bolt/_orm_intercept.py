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
from django.db import DEFAULT_DB_ALIAS, connections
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
from django.db.models.sql.query import Query
from django.utils.functional import cached_property

from . import (
    _orm_direct,
    _orm_native,
    _orm_nested,
    _orm_postgres,
    _orm_resolved,
    _orm_runtime,
    _orm_transaction,
    async_orm,
    concurrency,
)
from ._orm_eligibility import can_bind, dispatch_checks, has_empty_predicate, recheck_file_write
from ._worker_loop import WorkerLoop


class _Call:
    __slots__ = ("local", "loop")

    def __init__(self, loop: asyncio.AbstractEventLoop | None, *, local=False):
        self.loop = loop
        self.local = local


_call: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("bolt_orm_caller", default=None)
_django_call = SyncToAsync.__call__
_writes = False
_PENDING = object()


@wraps(_django_call)
async def _handoff(self, *args, **kwargs):
    # Check affinity before asgiref changes threads. In particular an
    # async_to_sync caller owns its connection, even in autocommit.
    loop = None
    if (
        async_orm.enabled
        and self._thread_sensitive
        and (concurrency._atomic.get() is None or _writes and _orm_direct.related_write(self.func))
    ):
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
    if loop is None:
        enclosing = _call.get()
        if enclosing is None:
            return await _django_call(self, *args, **kwargs)
        # A sync helper can re-enter its original async caller via
        # async_to_sync(). Its thread-sensitive work still belongs to the
        # outer Django connection. Never move these cursors to a pool.
        if (
            async_orm.enabled
            and self._thread_sensitive
            and enclosing.loop is _get_running_loop()
            and _orm_runtime.has_executor()
        ):
            call = _Call(enclosing.loop, local=True)
        else:
            call = _Call(None)
    else:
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


def _local_wrapper(db: Any) -> bool:
    """Check the PostgreSQL wrapper belonging to the current context."""
    return (
        type(db).__module__ == async_orm._BACKEND_MODULE
        and getattr(db.Database, "AsyncClientCursor", None) is not None
        and type(db.alias) is str
        and db.alias in connections
        and db is connections[db.alias]
    )


def _owns_connection(db: Any) -> bool:
    return _get_running_loop() is None and _local_wrapper(db)


def _caller(db: Any) -> bool:
    call = _call.get()
    local = SyncToAsync.threadlocal
    return (
        call is not None
        and call.loop is not None
        and call.loop is getattr(local, "main_event_loop", None)
        and getattr(local, "main_event_loop_pid", None) == os.getpid()
        and _owns_connection(db)
    )


def _can_dispatch(db: Any) -> bool:
    return (
        not db.in_atomic_block
        and not db.needs_rollback
        and (db.connection is None or db.autocommit)
        and not db.execute_wrappers
        and concurrency._atomic.get() is None
    )


_LOOP_FEATURES = frozenset(
    (
        "supports_tuple_lookups",
        "supports_tuple_comparison_against_subquery",
        "supports_over_clause",
        "supports_frame_exclusion",
    )
)
_WORKER_FEATURES = frozenset(
    (
        # Keep database and DDL policy on its wrapper. Neither policy
        # changes the SELECTs issued by the migration recorder.
        "can_rollback_ddl",
        "supports_foreign_keys",
        "can_use_chunked_reads",
        "allows_group_by_selected_pks",
        "allows_group_by_select_index",
        "has_select_for_update",
        "has_select_for_update_nowait",
        "has_select_for_update_skip_locked",
        "has_select_for_update_of",
        "has_select_for_no_key_update",
        "select_for_update_of_column",
        "supports_select_for_update_with_limit",
        "for_update_after_from",
    )
)


def _ordinary_backend(db, *, worker=False):
    # Each thread has its own backend objects. A feature override can
    # change the SQL, even with the same database alias.
    for part in (db.features, db.ops):
        for name, value in vars(part).items():
            if name in ("connection", "_cache"):
                continue
            default = getattr(type(part), name, None)
            if value is not default and type(default) is not cached_property:
                if worker and part is db.features and name == _orm_resolved.GROUPING_HOOK:
                    continue
                # Batch size is fixed before SQL compilation. IN limits can
                # run custom code and are isolated by the worker planner.
                if worker and part is db.ops and name in ("bulk_batch_size", "max_in_list_size"):
                    continue
                # Only explicit booleans supported by the renderer can be
                # copied to a loop connection. Others stay on their owner.
                if (
                    part is db.features
                    and (name in _LOOP_FEATURES or worker and name in _WORKER_FEATURES)
                    and type(value) is bool
                    and type(default) is bool
                ):
                    continue
                return False
    return True


def _compile(compiler, pool, wrapper, recheck_files):
    # Django uses this compiler's select metadata to build rows later.
    # Only borrow the loop's wrapper for the synchronous part. Restore
    # the thread's wrapper before any await, even on EmptyResultSet.
    # Check before both the native renderer and Django's optional as_sql().
    if recheck_files and not recheck_file_write(compiler):
        return None
    original = compiler.connection
    overrides = vars(original.features)
    if not _LOOP_FEATURES.isdisjoint(overrides):
        # Do not change flags on the shared loop wrapper, even temporarily.
        wrapper = copy(wrapper)
        wrapper.features = copy(wrapper.features)
        wrapper.features.connection = wrapper
        for name in _LOOP_FEATURES:
            if name in overrides:
                setattr(wrapper.features, name, overrides[name])
    compiler.connection = wrapper
    try:
        # _Execution already validated this statement on the caller's
        # thread. Preserve that compiler's metadata for results_iter().
        native = _orm_resolved.compile_statement(compiler, checked=True)
        # A changed adapter or field hook can invalidate a statement after
        # the caller's query walk. It must not run on the borrowed wrapper.
        if native is not None or _orm_native.enabled or _orm_native.resolved_only:
            return native
        if type(compiler) is SQLCompiler:
            return pool.select_cache.compile(compiler)
        return compiler.as_sql()
    finally:
        compiler.connection = original


def _run(compiler, write, statement=None, *, recheck_files=False):
    db = compiler.connection
    if not db.queries_logged:
        return _sync_dispatch(compiler, write, statement, None, recheck_files)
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

        compiled, result = _sync_dispatch(compiler, write, statement, record, recheck_files)
        if debug is not None and result is None and not write:
            # The pool rejected a replacement connection after a stale
            # link failed before send. Keep the original query timer.
            with db.cursor() as cursor:
                debug.cursor = cursor.cursor
                CursorWrapper.execute(cursor, *(statement or compiled))
                result = cursor.fetchall()
        return compiled, result


async def _dispatch(compiler, write, statement, record, recheck_files):
    """Return the compiled SQL and the result of at most one statement.

    A None result lets the thread run the statement before any send.
    _PENDING means Django must still dispatch each individual statement.
    """
    # Use asgiref's return path for cancellation and nested thread-sensitive
    # work. It installs a CurrentThreadExecutor, so check affinity at entry.
    loop = asyncio.get_running_loop()
    call = _call.get()
    if not async_orm.enabled or call is None or call.local or call.loop is not loop:
        return None, None
    alias = compiler.connection.alias
    database = async_orm._database_on(loop, alias)
    if database is None:
        return None, None
    pool, wrapper = database
    if pool.pg_version is None and pool.preparing.locked():
        return None, None
    # A sync worker can hold the last executor slot that an opener needs.
    scope = _call.set(None)
    token = async_orm._no_slot_wait.set(True)
    compiled = None
    try:
        # An empty predicate can elide a complete statement, including a
        # COUNT from an empty manager. Do not open a cold pool just to find
        # out. If it survives (e.g. a negation), prepare before dispatch.
        defer = (
            pool.pg_version is None
            and not write
            and statement is None
            and compiler.elide_empty
            and has_empty_predicate(compiler.query)
        )
        if not defer and (not await async_orm._prepare(pool, wrapper) or pool.pg_version is None):
            return None, None
        if statement is None:
            compiled = _compile(compiler, pool, wrapper, recheck_files)
            if compiled is None:
                # No statement was sent. Compile on the owner and let its
                # cursor decide whether the finished parameters can travel.
                return None, _PENDING
            if type(compiler) is SQLInsertCompiler:
                if len(compiled) != 1:
                    return compiled, _PENDING
                statement = compiled[0]
            else:
                statement = compiled
            if not statement[0]:
                return compiled, None
        if defer and (not await async_orm._prepare(pool, wrapper) or pool.pg_version is None):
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
            if (
                self.local is None
                and _caller(db)
                and _can_dispatch(db)
                and type(sql) is str
                and can_bind(params, db.Database)
            ):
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

    def pin(self, execute, sql, params, many, context):
        # An expression can establish session state while rendering SQL.
        # Keep the final statement on the cursor owner's physical connection.
        self.result = None
        return execute(sql, params, many, context)


class _Execution:
    """Give execute_sql a private cursor without replacing Django's cursor factory.

    Django sets returning_fields before compiling writes. It also
    reads the same metadata and applies its converters afterwards.
    """

    __slots__ = ("compiler", "connection")

    def __init__(self, compiler, write, *, local=False):
        self.compiler = compiler
        # A transaction, server-side cursor or execute wrapper owns its
        # connection. Keep Django's cursor factory and lifetime intact.
        self.connection = compiler.connection if local else _Connection(compiler, write)

    def __getattr__(self, name):
        return getattr(self.compiler, name)

    def _owner_sql(self, *, checked=False, leased=False, extensions=False):
        compiler = self.compiler
        db = compiler.connection
        bridge = self.connection
        pending = bridge is not db and bridge.result is _PENDING
        if pending:
            # Observe only compilation on this worker. Django can open its
            # first connection here and install further execute wrappers.
            observer = bridge.pin
            db.execute_wrappers.append(observer)
        try:
            if checked or extensions:
                compiled = _orm_resolved.compile_statement(
                    compiler, checked=checked, leased=leased, extensions=extensions, owner=True
                )
                if compiled is not None:
                    return compiled
            return compiler.as_sql()
        finally:
            if pending:
                # Preserve any wrappers installed by connection_created.
                for index, wrapper in enumerate(db.execute_wrappers):
                    if wrapper is observer:
                        del db.execute_wrappers[index]
                        break

    def as_sql(self):
        # Django asks for the cursor before as_sql() for inserts and
        # afterwards for selects. Both read the result from this bridge.
        compiler = self.compiler
        connection = compiler.connection
        local = self.connection is connection
        custom_in = _orm_resolved.worker_in(connection)
        worker = local or custom_in or _orm_resolved.worker_grouping(connection)
        if _ordinary_backend(connection, worker=worker):
            # A nested lock is visible only after walking the expressions.
            # Validate it on the owner, even to report an autocommit error.
            checks = None if custom_in else dispatch_checks(compiler, local=local)
            if checks is None:
                return self._owner_sql(extensions=True)
            if worker or checks.lease:
                return self._owner_sql(checked=True, leased=checks.lease)
            compiled, self.connection.result = _run(compiler, self.connection.write, recheck_files=checks.recheck_files)
            if compiled is not None:
                return compiled
            # Pool preparation or affinity can decline before compilation.
            # The worker still owns a usable compiler.
            if checks.recheck_files:
                return self._owner_sql(extensions=True)
            return self._owner_sql(checked=True)
        return self._owner_sql()

    @property
    def returning_fields(self):
        return self.compiler.returning_fields

    @returning_fields.setter
    def returning_fields(self, fields):
        self.compiler.returning_fields = fields


def inspect_query(query):
    # Query.sql_with_params() always asks for the default alias. The
    # caller owns this wrapper. Don't route or submit statements for it.
    compiler = query.get_compiler(DEFAULT_DB_ALIAS)
    if type(compiler) is SQLCompiler and _orm_resolved.enabled() and _local_wrapper(compiler.connection):
        return _Execution(compiler, False, local=True).as_sql()
    return compiler.as_sql()


def _intercept(original):
    @wraps(original)
    def execute(compiler, *args, **kwargs):
        kind = type(compiler)
        write = kind in (SQLInsertCompiler, SQLDeleteCompiler, SQLUpdateCompiler)
        if (write and _writes) or kind in (SQLCompiler, SQLAggregateCompiler):
            db = compiler.connection
            call = _call.get()
            proxy = db is _orm_postgres.default_connection
            if proxy and (db := _orm_postgres.default_backend()) is None:
                return original(compiler, *args, **kwargs)
            if compiler.using in (None, db.alias):
                if call is None or proxy or (not write and _get_running_loop() is not None):
                    # async_to_sync can carry the outer worker's _call back
                    # onto a loop. Synchronous reads still compile locally.
                    # Django checks async safety before opening a cursor.
                    if _orm_resolved.enabled() and (not write or _get_running_loop() is None) and _local_wrapper(db):
                        compiler = _Execution(compiler, write, local=True)
                elif _caller(db):
                    local = call.local or not _can_dispatch(db)
                    if not local and original is _execute_sql:
                        result = args[0] if args else kwargs.get("result_type", MULTI)
                        chunked = args[1] if len(args) > 1 else kwargs.get("chunked_fetch", False)
                        local = chunked or result == CURSOR or compiler.query.select_for_update
                    if not local or _orm_resolved.enabled():
                        compiler = _Execution(compiler, write, local=local)
        return original(compiler, *args, **kwargs)

    return execute


_execute_sql = BaseCompiler.execute_sql
_hooks = [(SyncToAsync, "__call__", _django_call, _handoff)]
if _orm_nested.REPLACEMENT is not None:
    _hooks.append((Query, "as_sql", *_orm_nested.REPLACEMENT))
if _orm_nested.PARAMETERS is not None:
    _hooks.append((Query, "sql_with_params", *_orm_nested.PARAMETERS))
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
