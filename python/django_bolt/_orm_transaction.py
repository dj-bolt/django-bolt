"""PostgreSQL transactions and savepoints for QuerySets and parameterized SQL on a Bolt worker."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from typing import Any

from django.conf import settings
from django.db import NotSupportedError, connections
from django.db.models import QuerySet
from django.db.models.query import MAX_GET_RESULTS
from django.db.models.sql import Query
from django.db.transaction import TransactionManagementError

from . import _orm_native, _orm_rows, _orm_runtime, _orm_writes, async_orm
from ._orm_construction import filter_for_read
from ._orm_eligibility import can_bind
from ._orm_queryset import standard_queryset
from .concurrency import _atomic, run_in_orm_executor

# Route robust hook errors through the same channel as Django transaction hooks.
logger = logging.getLogger("django.db.backends.base")

# The context manager owns transaction control. The driver uses PostgreSQL's
# extended protocol, which accepts just one statement per execution.
# Django wraps compound queries in parentheses. Match a complete keyword
# without copying the rest of the SQL. PostgreSQL allows $ in identifiers.
_STATEMENT = re.compile(r"[\s(]*(?ai:SELECT|TABLE|VALUES|WITH|INSERT|UPDATE|DELETE|MERGE)(?![\w$])")


async def _call_hook(func: Callable[[], Any], robust: bool, *, deferred: bool) -> None:
    try:
        if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(type(func).__call__):
            await func()
        else:
            # A synchronous callback may use the sync ORM or block. A
            # decorator can also conceal an async function's return value.
            result = await run_in_orm_executor(func)
            if inspect.isawaitable(result):
                await result
    except Exception as exc:
        if not robust:
            raise
        name = getattr(func, "__qualname__", func)
        if deferred:
            logger.exception("Error calling %s in on_commit() during transaction (%s).", name, exc)
        else:
            logger.exception("Error calling %s in on_commit() (%s).", name, exc)


class _TransactionPool:
    """The worker ORM's query interface on a lease with no acquisition or replay."""

    __slots__ = ("_cursors", "_tx", "alias", "pg_version", "select_cache", "wrapped")

    def __init__(self, tx: Transaction, pool: Any) -> None:
        self._tx = tx
        self._cursors: set[str] = set()
        self.alias = pool.alias
        self.pg_version = pool.pg_version
        self.select_cache = pool.select_cache
        self.wrapped = pool.wrapped

    def _check_statement(self, wrapper: Any, params: Any) -> None:
        if wrapper.alias != self.alias:
            raise TransactionManagementError(f"Expected a query on the transaction database {self.alias!r}.")
        if params and not can_bind(params, wrapper.Database):
            raise NotSupportedError("An ORM parameter requires synchronous binding outside this transaction.")

    async def fetch(self, wrapper: Any, sql: str, params: Any) -> list[tuple[Any, ...]]:
        self._check_statement(wrapper, params)
        return await self._tx.fetch(sql, params)

    insert = fetch

    async def command(self, wrapper: Any, sql: str, params: Any) -> int:
        self._check_statement(wrapper, params)
        return await self._tx.execute(sql, params)


class Transaction:
    """A single PostgreSQL session leased to the task that entered transaction()."""

    __slots__ = (
        "_callbacks",
        "_collecting",
        "_execute_batch",
        "_failed",
        "_owner",
        "_savepoint_id",
        "_session",
        "orm_pool",
    )

    def __init__(self, session: Any, pool: Any, batch: Any) -> None:
        self._collecting = False
        self._callbacks: list[tuple[Callable[[], Any], bool]] | None = None
        self._savepoint_id = 0
        self.orm_pool = _TransactionPool(self, pool)
        self._session = session
        self._execute_batch = batch
        self._owner = asyncio.current_task()
        self._failed = False

    def _check_owner(self) -> None:
        if self._session is None:
            raise TransactionManagementError("The transaction has ended.")
        if self._owner is not asyncio.current_task():
            raise TransactionManagementError("Use the transaction only in the task that opened it.")

    def _check(self) -> None:
        self._check_owner()
        if self._failed:
            raise TransactionManagementError("A statement failed. Leave the transaction to roll back.")

    def on_commit(self, func: Callable[[], Any], robust: bool = False) -> None:
        """Register a no-argument callback on this lease. Registration is synchronous.

        Callbacks run in order once COMMIT succeeds and the lease is released.
        A rollback discards hooks registered within its scope. With robust=True
        an ordinary callback exception is logged and later callbacks still run.
        """
        self._check()
        if not callable(func):
            raise TypeError("on_commit()'s callback must be a callable.")
        if self._callbacks is None:
            self._callbacks = []
        self._callbacks.append((func, robust))

    async def _run(self, sql: str, params: Any, *, rows: bool) -> Any:
        self._check()
        try:
            if not isinstance(sql, str) or not _STATEMENT.match(sql):
                raise TransactionManagementError(
                    "Expected a single SELECT, TABLE, VALUES, WITH, INSERT, UPDATE, DELETE or MERGE statement."
                )
            return await self._session(sql, params, rows=rows)
        except BaseException:
            self._failed = True
            raise

    async def fetch(self, sql: str, params: Any = None) -> list[tuple[Any, ...]]:
        """Return rows as tuples from one query or a write with RETURNING."""
        return await self._run(sql, params, rows=True)

    async def execute(self, sql: str, params: Any = None) -> int:
        """Execute one statement and return its row count, or -1 if unknown."""
        return await self._run(sql, params, rows=False)

    async def _batch(self, statements: list, *, rows: bool) -> list:
        """Run an ordered group compiled by the bulk ORM on this lease."""
        self._check()
        try:
            return await self._execute_batch(statements, rows=rows)
        except BaseException:
            self._failed = True
            raise

    async def _control(self, sql: str) -> None:
        # Transaction control bypasses the public SQL allowlist. A failed
        # control command must prevent COMMIT even if the caller catches it.
        try:
            self._check_owner()
            await self._session(sql)
        except BaseException:
            self._failed = True
            raise

    async def _rollback_to(self, name: str, callback_count: int, open_cursors: set[str] | tuple[()]) -> None:
        await self._control(f"ROLLBACK TO SAVEPOINT {name}")
        await self._control(f"RELEASE SAVEPOINT {name}")
        # PostgreSQL already discarded any cursors opened after this savepoint.
        self.orm_pool._cursors.intersection_update(open_cursors)
        if self._callbacks:
            del self._callbacks[callback_count:]
        self._failed = False

    @asynccontextmanager
    async def savepoint(self) -> AsyncIterator[Transaction]:
        """Roll back just this block on an exception or a failed SQL statement."""
        self._check()
        callback_count = len(self._callbacks) if self._callbacks else 0
        open_cursors = self.orm_pool._cursors.copy() if self.orm_pool._cursors else ()
        self._savepoint_id += 1
        name = f"bolt_sp_{self._savepoint_id}"
        await self._control(f"SAVEPOINT {name}")
        try:
            yield self
        except asyncio.CancelledError:
            # The lease may have closed while executing a statement.
            self._failed = True
            raise
        except BaseException:
            with suppress(Exception):
                await self._rollback_to(name, callback_count, open_cursors)
            raise
        else:
            if self._failed:
                # The caller caught a statement failure inside this block.
                await self._rollback_to(name, callback_count, open_cursors)
            else:
                await self._control(f"RELEASE SAVEPOINT {name}")

    def _check_queryset(self, queryset: QuerySet) -> None:
        self._check()
        if (
            not standard_queryset(queryset)
            or (
                queryset._query.combinator
                if _orm_native.is_plan(queryset)
                else type(queryset.query) is not Query or queryset.query.combinator
            )
            or queryset._prefetch_related_lookups
            or queryset._iterable_class.__module__ != async_orm._ITERABLES_MODULE
            or not getattr(queryset, "_cloning_enabled", True)
        ):
            raise NotSupportedError("A loop transaction requires a standard, uncombined QuerySet without prefetches.")

    def _check_database(self, queryset: QuerySet) -> async_orm._Database:
        alias = self.orm_pool.alias
        if queryset.db != alias:
            raise TransactionManagementError(f"The QuerySet must use the transaction database {alias!r}.")
        wrapper = connections[alias]
        if wrapper.execute_wrappers or wrapper.in_atomic_block:
            raise NotSupportedError("Cannot run transactional queries with a Django wrapper or atomic block.")
        wrapper.__dict__.setdefault("pg_version", self.orm_pool.pg_version)
        return async_orm._Database(self.orm_pool, wrapper)

    async def _read(self, clone: QuerySet, *, single: bool = False) -> list:
        database = self._check_database(clone)
        alias = self.orm_pool.alias
        if _orm_native.is_plan(clone):
            rows = await async_orm._native_select(clone, database, "get" if single else "all")
            if rows is not async_orm._MISSING:
                return rows
        query = clone.query
        if single:
            if query.can_filter() and not query.distinct_fields:
                query.clear_ordering(force=True)
            # PostgreSQL supports LIMIT with SELECT FOR UPDATE.
            query.set_limits(high=MAX_GET_RESULTS)
        compiler = query.get_compiler(using=alias)
        rows = await async_orm._rows(self.orm_pool, compiler)
        if rows is None:
            raise NotSupportedError("The query cannot be compiled on the transaction's connection.")
        # The native row builder also declines late initialization hooks.
        if self._collecting and _orm_rows._has_listeners(clone.model):
            raise NotSupportedError("A model receiver connected during a cascade read.")
        return async_orm._build(clone, compiler, rows, alias)

    async def all(self, queryset: QuerySet) -> list:
        """Read fresh rows on this lease, leaving the original result cache untouched."""
        self._check_queryset(queryset)
        return await self._read(queryset._chain())

    async def get(self, queryset: QuerySet, /, *args: Any, **kwargs: Any) -> Any:
        """Fetch exactly one row with Django's get() filters and exceptions."""
        self._check_queryset(queryset)
        if _orm_native.is_plan(queryset):
            clone = queryset.filter(*args, **kwargs)
        else:
            clone = filter_for_read(queryset, *args, **kwargs)
        return async_orm._one(queryset.model, await self._read(clone, single=True))

    async def update(self, queryset: QuerySet, /, **fields: Any) -> int:
        """Apply one Django UPDATE on the lease. Never fall back to another connection."""
        self._check_queryset(queryset)
        if not _orm_writes._can_update(queryset):
            raise NotSupportedError("A transaction requires a single-table, unsliced update.")
        clone = queryset._chain()
        clone._for_write = True
        database = self._check_database(clone)
        statement = _orm_writes._update_sql(clone, database.wrapper, fields, in_transaction=True)
        if statement is None:
            raise NotSupportedError("A transaction cannot update multiple tables in one statement.")
        count = await self.orm_pool.command(database.wrapper, *statement) if statement[0] else 0
        queryset._result_cache = None
        return count


_active: ContextVar[Transaction | None] = ContextVar("django_bolt_transaction", default=None)


def active_atomic() -> Transaction | None:
    """Check a copied context too, so a child task cannot borrow or escape the lease."""
    tx = _atomic.get()
    if tx is not None:
        tx._check()
    return tx


def allow_fallback() -> None:
    """An ORM thread would use a different connection outside the atomic block."""
    if active_atomic() is not None:
        raise NotSupportedError("Cannot fall back to an ORM thread inside async_orm.atomic().")


# A direct adapter can decline a query. Never send Django's own
# sync_to_async fallback back through that same adapter.
_in_fallback = ContextVar("bolt_orm_fallback", default=False)


async def fallback(method, /, *args, **kwargs):
    allow_fallback()
    token = _in_fallback.set(True)
    try:
        return await method(*args, **kwargs)
    finally:
        _in_fallback.reset(token)


def _same_database(tx: Transaction, alias: str) -> None:
    if tx.orm_pool.alias != alias:
        raise TransactionManagementError(f"Expected the transaction database {tx.orm_pool.alias!r}.")


async def on_commit(func: Callable[[], Any], using: str = "default", robust: bool = False) -> None:
    """Register a callback on the current Bolt atomic() or transaction().

    Without a Bolt transaction, run the callback immediately. Sync callbacks
    run on the ORM executor and async callbacks run on the event loop. This
    helper does not participate in Django's synchronous transactions.
    """
    tx = _active.get()
    if tx is not None:
        tx._check_owner()
        _same_database(tx, using)
        tx.on_commit(func, robust)
        return
    if not callable(func):
        raise TypeError("on_commit()'s callback must be a callable.")
    await _call_hook(func, robust, deferred=False)


@asynccontextmanager
async def write_transaction(alias: str) -> AsyncIterator[Transaction]:
    """Give a multi-statement ORM method either a private lease or a savepoint."""
    tx = active_atomic()
    if tx is not None:
        _same_database(tx, alias)
        async with tx.savepoint():
            yield tx
        return
    outer = _active.get()
    if outer is not None and outer._session is not None:
        # An ordinary ORM method inside explicit transaction() must stay
        # independent. The caller may fall back before it starts writing.
        raise NotSupportedError("An independent ORM write needs a separate connection.")
    async with transaction(alias) as tx:
        yield tx


@asynccontextmanager
async def atomic(using: str = "default") -> AsyncIterator[Transaction]:
    """Use one connection for supported loop ORM calls in the current task.

    A nested atomic() on the same alias uses a PostgreSQL savepoint.
    Explicit transaction() blocks remain separate from this API.
    """
    outer = active_atomic()
    if outer is not None:
        _same_database(outer, using)
        async with outer.savepoint():
            yield outer
        return
    if not getattr(settings, _orm_writes.SETTING, False):
        raise NotSupportedError(f"async_orm.atomic() requires {_orm_writes.SETTING}.")
    with _orm_runtime.guard_transaction():
        async with transaction(using) as tx:
            token = _atomic.set(tx)
            try:
                yield tx
            finally:
                _atomic.reset(token)


@asynccontextmanager
async def transaction(using: str = "default") -> AsyncIterator[Transaction]:
    """Run explicit QuerySet operations and SQL in an on-loop PostgreSQL transaction.

    Only methods on tx use this session. Ordinary Django ORM calls,
    including writes, and other Bolt reads use independent connections.
    Supply values separately as psycopg parameters. Nesting and sharing tx
    across tasks are unsupported. An exception escaping the block rolls it
    back. Catching a failed statement inside the block also prevents commit.

    Example:
        async with async_orm.transaction() as tx:
            await tx.execute("UPDATE item SET name = %s WHERE id = %s", (name, pk))
            rows = await tx.fetch("SELECT name FROM item WHERE id = %s", (pk,))
    """
    outer = _active.get()
    if outer is not None and outer._session is not None:
        raise TransactionManagementError("Nested loop transactions are not supported.")
    async with async_orm._transaction_session(using) as (session, pool, batch):
        await session("BEGIN")
        tx = Transaction(session, pool, batch)
        token = _active.set(tx)
        try:
            yield tx
            tx._check_owner()
            if tx._failed:
                raise TransactionManagementError("A statement failed. The transaction was rolled back.")
        except asyncio.CancelledError:
            # The session closes on cancellation. Never wait for a statement
            # still in flight or replace the caller's cancellation exception.
            raise
        except BaseException:
            # If the connection has already closed, preserve the original
            # exception. The lease discards this session on any error.
            with suppress(Exception):
                await session("ROLLBACK")
            raise
        else:
            await session("COMMIT")
            callbacks = tx._callbacks
        finally:
            tx._callbacks = None
            tx._session = None
            tx._execute_batch = None
            tx.orm_pool = None
            tx._owner = None
            _active.reset(token)
    # A callback can itself need the only transaction connection. It must
    # also be free to open a new atomic block in this task.
    if callbacks:
        for func, robust in callbacks:
            await _call_hook(func, robust, deferred=True)
