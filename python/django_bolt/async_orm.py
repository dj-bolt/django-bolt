"""Run Django ORM statements on an eligible event loop.

_orm_intercept routes compiler I/O from thread-sensitive sync_to_async
calls, including custom code. The direct adapters below also avoid the
thread hop for supported operations.

Django's async ORM API is ``sync_to_async`` around the sync API, so each call
runs on a thread. With ``BOLT_ASYNC_ORM_ON_LOOP = True``, Bolt replaces these
read calls of ``QuerySet``: ``async for`` (``__aiter__``), ``aiterator()``,
``aget()``, ``afirst()``, ``alast()``, ``aexists()``, ``acount()``,
``aaggregate()``, ``acontains()``, ``ain_bulk()``, ``aearliest()`` and ``alatest()``.

For a read on the caller's loop, Bolt takes these steps.

1. Rust builds and compiles supported reads, joins and aggregates. Django compiles
   other queries. Set ``BOLT_ASYNC_ORM_NATIVE = False`` to keep Django's builder.
2. The pool sends SQL and reads the result. The event loop serves other
   requests while PostgreSQL works. A connection can handle many statements.
3. Bolt builds plain models, related objects and projections. Django applies
   field converters and runs custom hooks.

Django opens each loop connection: see ``_connect``. The connection thus has
the parameters, the session state and the type adapters of each Django
connection to the same database, and the same query gives the same rows. No
thread has a loop connection, so it does not see the open transaction of a
thread. Each read that the loop cannot run as the sync ORM runs it uses
Django's own method, which runs on a thread: see ``_row_database``.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import ctypes
import itertools
import logging
import math
import operator
import sys
import threading
import time
from collections.abc import Coroutine
from functools import lru_cache, partial
from inspect import getattr_static
from types import BuiltinFunctionType, FunctionType
from typing import Any, NamedTuple

import django
from asgiref.sync import SyncToAsync
from django.conf import settings
from django.core.exceptions import EmptyResultSet, FieldDoesNotExist, ImproperlyConfigured, SynchronousOnlyOperation
from django.db import connections
from django.db.backends.utils import CursorDebugWrapper, CursorWrapper
from django.db.models.query import (
    MAX_GET_RESULTS,
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    QuerySet,
    ValuesIterable,
    ValuesListIterable,
    aprefetch_related_objects,
)
from django.db.models.sql.constants import SINGLE
from django.db.transaction import TransactionManagementError
from django.db.utils import (
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
)

from . import (
    _core,
    _orm_intercept,
    _orm_native,
    _orm_resolved,
    _orm_runtime,
    _orm_scalar,
    _orm_transaction,
    _orm_watch,
    _orm_writes,
)
from ._orm_aggregates import count_result, count_state, standard_aggregation
from ._orm_compiler import SelectCache
from ._orm_construction import can_fold_clone, filter_for_read, one_row
from ._orm_eligibility import can_bind, has_empty_predicate, owner_converters
from ._orm_hooks import CLASS_METADATA, configure_method, constants, original
from ._orm_prefetch import prefetch
from ._orm_queryset import has_routers, standard_queryset
from ._orm_rows import ConvertedRows, ProjectedRows, RowShape, model_rows, native_rows, standard_iterator
from ._orm_runtime import close_loop_connections as close_loop_connections
from ._orm_schema import standard_row_hooks
from ._orm_transaction import atomic as atomic
from ._orm_transaction import on_commit as on_commit
from ._orm_transaction import transaction as transaction
from ._worker_loop import WorkerLoop
from .concurrency import _thread_count, in_lane_mode, run_in_orm_executor

logger = logging.getLogger(__name__)
_WORKER_CALL_SOON = WorkerLoop.call_soon

SETTING = "BOLT_ASYNC_ORM_ON_LOOP"
# The limits of a pool, with the defaults of the sqlx pool.
CONNECTIONS_VARIABLE = "DJANGO_BOLT_LOOP_CONNECTIONS"
DEFAULT_CONNECTIONS = 10
DEFAULT_ACQUIRE_SECONDS = 30.0
DEFAULT_IDLE_SECONDS = 600.0
DEFAULT_LIFETIME_SECONDS = 1800.0
# The statements that one connection can have in flight. With 1, a connection has one statement at a time.
PIPELINE_VARIABLE = "DJANGO_BOLT_LOOP_PIPELINE_DEPTH"
DEFAULT_PIPELINE_DEPTH = 16

# How ``_Pool.finished`` finds a slow statement. The time of the fastest
# statements goes up by this factor for each statement that is slower.
_FASTEST_DRIFT = 1.05
# A statement is slow after this many times the time of the fastest
# statements, plus this margin in seconds.
_SLOW_FACTOR = 2.0
_SLOW_MARGIN = 0.001
# Keep a bounded history of short, unqueued SELECTs. The hints affect
# scheduling only. No SQL text, bound values or results stay in the history.
_READ_HINTS = 128
_SHORT_SAMPLES = 2
# A long pause disqualifies the query for a full pair of ordinary pipelines.
_SHORT_COOLDOWN = 2 * DEFAULT_PIPELINE_DEPTH
# A cancel request that does not end in this time closes its connection: see
# ``_Connection.abandon``. ``cancel_safe`` of psycopg waits for the same time.
_CANCEL_SECONDS = 30.0

# Django opens each loop connection and registers the PostGIS adapters.
# Other backends can change how a cursor runs a query.
_POSTGIS_MODULE = "django.contrib.gis.db.backends.postgis.base"
_BACKEND_MODULE = "django.db.backends.postgresql.base"
_BACKEND_MODULES = (_BACKEND_MODULE, _POSTGIS_MODULE)

# The order of ``DatabaseErrorWrapper``: the first match gives the Django class.
_DJANGO_ERRORS = (
    DataError,
    OperationalError,
    IntegrityError,
    InternalError,
    ProgrammingError,
    NotSupportedError,
    DatabaseError,
    InterfaceError,
    Error,
)

_django_aiter = QuerySet.__aiter__
_django_aiterator = QuerySet.aiterator
_django_aget = QuerySet.aget
_django_afirst = QuerySet.afirst
_django_alast = QuerySet.alast
_django_aexists = QuerySet.aexists
_django_acount = QuerySet.acount
_django_aaggregate = QuerySet.aaggregate
_django_aearliest = QuerySet.aearliest
_django_alatest = QuerySet.alatest
_django_acontains = QuerySet.acontains
_django_ain_bulk = QuerySet.ain_bulk
_django_earliest = original(QuerySet, "earliest")
_django_latest = original(QuerySet, "latest")
_django_contains = original(QuerySet, "contains")
_django_in_bulk = original(QuerySet, "in_bulk")
_django_order_by = original(QuerySet, "order_by")
_django_filter = original(QuerySet, "filter")
_django_iter = original(QuerySet, "__iter__")
_django_get_earliest = original(QuerySet, "_earliest")
_django_fetch_all = original(QuerySet, "_fetch_all")
_django_prefetch = original(QuerySet, "_prefetch_related_objects")
_django_get = original(QuerySet, "get")
_django_first = original(QuerySet, "first")
_django_last = original(QuerySet, "last")
_django_exists = original(QuerySet, "exists")
_django_count = original(QuerySet, "count")
_django_aggregate = original(QuerySet, "aggregate")

# The module of the iterable classes of Django. Another iterable class can
# query while it builds the rows, which only a thread can do.
_ITERABLES_MODULE = QuerySet.__module__

_thread_sensitive_context = SyncToAsync.thread_sensitive_context
_MISSING: Any = object()

# The Rust object that sends the statements of a ``_Connection``. The Windows
# build does not have it, and the setting has no effect there.
_Libpq: Any = getattr(_core, "LibpqConnection", None)

# The codes of the error fields of libpq (``PG_DIAG_SEVERITY`` and ``PG_DIAG_SQLSTATE``).
_SEVERITY = ord("S")
_SQLSTATE = ord("C")

# True when the setting is on. ``configure`` sets it.
enabled = False

# The connections of each loop for each database. ``configure`` sets the limit.
_connection_limit = DEFAULT_CONNECTIONS
# The statements in flight on one connection. ``configure`` sets the limit.
_pipeline_depth = DEFAULT_PIPELINE_DEPTH
# A related read or a waiting sync worker can hold resources needed by a pool opener.
_no_slot_wait = contextvars.ContextVar("django_bolt_no_slot_wait", default=False)

# Pool timeouts (defaults of the sqlx pool). A read waits this long for a free connection.
_acquire_seconds = DEFAULT_ACQUIRE_SECONDS
# A connection that no query used for this time closes.
_idle_seconds = DEFAULT_IDLE_SECONDS
# A connection older than this time closes before its next use.
_lifetime_seconds = DEFAULT_LIFETIME_SECONDS

# Makes the Sentry span of one statement, or None when Sentry does not record the queries: see ``_sentry_span``.
_query_span: Any = None

# True when Django Debug Toolbar middleware is registered on any API in this process.
# In production without Debug Toolbar, this stays False so the hot path pays zero cost.
_djdt_enabled = False
# Set to True for a request whose only lane-requiring middleware is DebugToolbarMiddleware.
# Loop reads then run on WorkerLoop (matching production) while writes/fallbacks keep the lane.
_allow_loop_reads: contextvars.ContextVar[bool] = contextvars.ContextVar("django_bolt_allow_loop_reads", default=False)
# The active SQLPanel of the current request when DebugToolbarMiddleware is showing the toolbar.
_djdt_sql_panel: contextvars.ContextVar[Any] = contextvars.ContextVar("django_bolt_djdt_sql_panel", default=None)

# The models whose rows only a thread can build: see ``_fetch_all``.
_models_on_threads: set[type] = set()


def enable_debug_toolbar() -> None:
    """Enable per-request Debug Toolbar SQLPanel recording for loop reads."""
    global _djdt_enabled
    _djdt_enabled = True


def allow_loop_reads() -> contextvars.Token[bool]:
    """Allow loop reads inside a request lane whose only lane middleware is DebugToolbarMiddleware."""
    return _allow_loop_reads.set(True)


def reset_allow_loop_reads(token: contextvars.Token[bool]) -> None:
    """Restore the loop-read override for the current request."""
    _allow_loop_reads.reset(token)


def set_djdt_sql_panel(panel: Any) -> contextvars.Token[Any]:
    """Bind the current request's Debug Toolbar SQLPanel so loop reads record into it."""
    return _djdt_sql_panel.set(panel)


def reset_djdt_sql_panel(token: contextvars.Token[Any]) -> None:
    """Clear the current request's Debug Toolbar SQLPanel binding."""
    _djdt_sql_panel.reset(token)


def can_run_on_loop() -> bool:
    """Return True when async ORM reads for the current request run on WorkerLoop."""
    return enabled and _loop_for_reads() is not None


# The loops that have a pool, for ``close_connections``.
_loops: list[WorkerLoop] = []
_loops_lock = threading.Lock()


def _connect(wrapper_class: type, settings_dict: dict[str, Any], alias: str) -> tuple[Any, Any]:
    """Open one connection as Django opens it, and return its wrapper and a cursor. Runs on an ORM pool thread.

    Django connects with the parameters of the settings, sets the role and
    the time zone, and calls each ``connection_created`` receiver. The
    connection thus has the session state and the type adapters of each
    Django connection. The wrapper is not in ``django.db.connections``, so no
    thread has this connection.
    """
    own = wrapper_class(settings_dict, alias)
    try:
        own.ensure_connection()
        cursor = own.create_cursor()
        # The cached value. The event loop cannot read it from the server.
        own.pg_version  # noqa: B018
    except BaseException:
        own.close()
        raise
    return own, cursor


def _libpq_addresses(database: Any) -> dict[str, int] | None:
    """Return the address of each libpq function that Rust calls, or None when psycopg does not give them.

    Rust must call the libpq that holds the connections of psycopg. The
    ctypes implementation of psycopg has that library as an object. The C
    implementation is an extension module that links to the library. A symbol
    lookup from that module searches the libraries that the module needs.
    """
    pq = database.pq
    implementation = sys.modules[pq.PGconn.__module__]
    if pq.__impl__ == "python":
        library = getattr(implementation.impl, "pq", None)
        if library is None:
            return None
    else:
        library = ctypes.CDLL(implementation.__file__)
    addresses = {}
    for name in _Libpq.FUNCTIONS:
        function = getattr(library, name, None)
        if name == "PQpipelineSync":
            # libpq 17 added the same C signature without the implicit
            # flush. Rust still sends a Sync per statement. It flushes
            # once after all statements ready for this socket.
            function = getattr(library, "PQsendPipelineSync", function)
        if function is None:
            return None
        addresses[name] = ctypes.cast(function, ctypes.c_void_p).value
    return addresses


def _worker_result(statement: _Statement, result: tuple[int, Any, Any], service: float | None) -> None:
    # The native pump has no asyncio.Handle to isolate callback context.
    # The waiting Task already owns the context that it will resume in.
    contextvars.Context().run(_deliver, statement, result, service)


def _deliver(statement: _Statement, result: tuple[int, Any, Any], service: float | None) -> None:
    """Take the result of a statement from Rust, or the end of a cancel request. Runs on the event loop.

    ``service`` is the time from the send to the result, in seconds. Only a
    statement that went out on an idle connection has one.
    """
    link = statement.link
    kind = result[0]
    if kind == _Libpq.CANCEL_SENT:
        link.cancelling = False
        # The timer is gone when the request ended after ``_CANCEL_SECONDS``.
        if link.cancel_timer is not None:
            link.cancel_timer.cancel()
            link.cancel_timer = None
        if result[2] is not None:
            logger.warning("The server did not get the cancel request of a loop query: %s", result[2])
        if not link.in_flight:
            link.pool.settle(link)
        return
    statement.pending = False
    if statement.plan:
        # Update even if the waiter was cancelled. The server can have
        # prepared the statement before the cancellation reached it.
        link.binding.completed(statement, kind)
    if statement.fingerprint is not None and not statement.abandoned:
        if kind == _Libpq.ROWS:
            link.pool.record_read(link, statement.fingerprint, service)
        else:
            link.pool.read_samples.pop(statement.fingerprint, None)
            link.pool.short_links.pop(link, None)
    if statement.abandoned:
        # The read stopped, and does not wait for the result.
        link.abandoned -= 1
    elif not statement.waiter.done():
        # A task cancelled on this tick marks the waiter cancelled before its
        # except CancelledError block sets ``abandoned``. Always finish the pool
        # slot so cancellation cannot leak ``link.in_flight``.
        statement.waiter.set_result(result)
    link.pool.finished(link, kind, service)


class _StaleConnection(Exception):  # noqa: N818 - not an error of the caller: the pool takes another connection
    """The connection ended before the send. The server did not get the statement."""


class _OnThread(Exception):  # noqa: N818 - not an error of the caller: the read uses Django's own method
    """The pool found that only a thread can run its reads: see ``_Pool._open``."""


class _LoaderContext(NamedTuple):
    """psycopg adaptation context for one statement in a pipeline."""

    adapters: Any
    connection: Any


def _can_split_columns(loaders: dict, database: Any) -> bool:
    # A custom constructor can register loaders for later columns. Inspect
    # the constructor without invoking user descriptors or metaclasses.
    implementation = getattr(sys.modules.get("psycopg._cmodule"), "_psycopg", None)
    loader_meta = type(database.adapt.Loader)
    for loader in loaders.values():
        if type(loader) is not type and type(loader) is not loader_meta:
            return False
        init = getattr_static(loader, "__init__", None)
        new = getattr_static(loader, "__new__", None)
        if implementation is not None and init is object.__init__ and type(new) is BuiltinFunctionType:
            # psycopg's generated array loaders inherit their C constructor.
            base = new.__self__
            if type(base) is type and getattr(implementation, base.__name__, None) is base:
                continue
        if type(init) is not FunctionType or new is not object.__new__:
            return False
        source = init.__globals__.get("__name__", "")
        if type(source) is not str or not source.startswith(("psycopg.", "django.db.backends.postgresql.")):
            return False
    return True


def _loader_guard(cursor: Any, database: Any) -> tuple[Any, tuple[list, dict, bool] | None]:
    """Pin the current text loader table using psycopg's copy-on-write adapter map."""
    adapters = cursor.adapters
    adapter_map = getattr(database.adapt, "AdaptersMap", None)
    if type(adapters) is not adapter_map:
        return cursor, None
    tables = getattr(adapters, "_loaders", None)
    if type(tables) is not list or len(tables) != 2 or type(tables[0]) is not dict:
        return cursor, None
    # A loader may already have been registered directly on this cursor.
    # Sharing its map forces the next registration to replace the table.
    snapshot = adapter_map(adapters)
    saved = getattr(snapshot, "_loaders", None)
    if type(saved) is not list or len(saved) != 2 or saved is tables or saved[0] is not tables[0]:
        return cursor, None
    if getattr(adapters, "_own_loaders", None) != [False, False]:
        return cursor, None
    return _LoaderContext(snapshot, cursor.connection), (tables, saved[0], _can_split_columns(saved[0], database))


def _fresh_transformer(statement: _Statement, oids: tuple) -> Any:
    """Construct loaders under the connection lock. Some inspect libpq settings."""
    link = statement.link
    context = getattr(statement, "_loader_context", link.loader_context)
    transformer = link.database.adapt.Transformer(context)
    transformer.set_loader_types(oids, link.database.pq.Format.TEXT)
    return transformer


def _native_oids(cursor: Any, encoding: str) -> list[int]:
    """Only bypass psycopg when the actual cursor still has its stock loaders."""
    from psycopg.types import bool as boolean  # noqa: PLC0415
    from psycopg.types import numeric, string  # noqa: PLC0415

    # C implementations substitute their own classes for the Python loaders.
    # Compare identities rather than trusting an OID or a loader class name.
    implementation = getattr(sys.modules.get("psycopg._cmodule"), "_psycopg", None)
    types = {
        16: boolean.BoolLoader,
        17: string.ByteaLoader,
        20: numeric.IntLoader,
        21: numeric.IntLoader,
        23: numeric.IntLoader,
        26: numeric.IntLoader,  # oid
        700: numeric.FloatLoader,
        701: numeric.FloatLoader,
    }
    if encoding == "utf-8":
        # char, name, text, cidr, inet, bpchar, varchar and jsonb. Django
        # installs TextLoader for the network types and jsonb.
        types.update(dict.fromkeys((18, 19, 25, 650, 869, 1042, 1043, 3802), string.TextLoader))
    return [
        oid
        for oid, loader in types.items()
        if cursor.adapters.get_loader(oid, 0) is getattr(implementation, loader.__name__, loader)
    ]


_UNNAMED = (0, False, 0)


def _server_layout(auto: tuple, sql: str) -> tuple[bytes, tuple] | None:
    """Keep only the SQL and requested formats. psycopg chooses the wire types on each call."""
    layout = _Libpq.layout(sql)
    if layout is None:
        return None
    return layout[0], auto * layout[1]


class _Binding:
    """psycopg parameter adaptation and a bounded, session-local statement cache.

    An entry becomes reusable only after the server confirms the first execution.
    While a promotion is pending, other misses use unnamed statements. Hits on
    unrelated entries can still pipeline normally.
    """

    __slots__ = (
        "adapt",
        "counts",
        "cursor",
        "layouts",
        "limit",
        "names",
        "pending",
        "positional",
        "serial",
        "threshold",
    )

    def __init__(self, cursor: Any, pool: _Pool) -> None:
        self.adapt = pool.database.adapt
        self.positional = _positional_cursor(cursor, pool.database, server=True)
        self.layouts = pool.layouts if self.positional else None
        self.cursor = cursor
        self.threshold = cursor.connection.prepare_threshold
        limit = cursor.connection.prepared_max
        self.limit = 100 if limit is None else min(limit, 100)
        if self.limit <= 0:
            self.threshold = None
        self.counts: collections.OrderedDict[tuple, int] = collections.OrderedDict()
        self.names: collections.OrderedDict[tuple, int] = collections.OrderedDict()
        self.serial = 0
        self.pending: tuple | None = None

    def convert(self, sql: Any, params: Any) -> Any:
        cursor = self.cursor
        tx = self.adapt.Transformer(cursor)
        if (
            self.layouts is not None
            and type(params) is tuple
            and type(sql) is str
            and tx.encoding == "utf-8"
            and self.positional()
        ):
            layout = self.layouts(sql) if len(sql) <= 4096 else self.layouts.__wrapped__(sql)
            if layout is not None and len(layout[1]) == len(params):
                values = tx.dump_sequence(params, layout[1])
                return layout[0], tx.types or (), tx.formats or (), values
        # Let psycopg validate other layouts, including named and explicitly typed markers.
        cursor._tx = tx
        query = cursor._convert_query(sql, params)
        return query.query, query.types, query.formats or (), query.params or ()

    def send(self, statement: _Statement, bound: tuple) -> bool:
        link = statement.link
        sql, types, formats, params = bound
        statement.query = sql
        if len(types) > 65535:
            raise link.database.OperationalError(
                "sending query and params failed: number of parameters must be between 0 and 65535"
            )
        plan = _UNNAMED
        threshold = self.threshold
        if threshold is not None and len(sql) <= 4096 and len(types) <= 128 and sql.startswith(b"SELECT "):
            key = (sql, types)
            if name := self.names.get(key):
                self.names.move_to_end(key)
                plan = (name, False, 0)
            elif self.pending is None:
                count = self.counts.get(key, 0)
                if count >= threshold:
                    self.serial += 1
                    evict = next(iter(self.names.values())) if len(self.names) >= self.limit else 0
                    plan = (self.serial, True, evict)
                else:
                    self.counts[key] = count + 1
                    self.counts.move_to_end(key)
                    if len(self.counts) > self.limit:
                        self.counts.popitem(last=False)
        if plan is _UNNAMED and not types and not formats and not params:
            # The zero-argument wire protocol is identical. Avoid allocating empty binding arrays.
            return link.native.query(sql, statement)
        if not link.native.query_bound(sql, statement, types, formats, params, plan):
            return False
        if plan[0]:
            statement.plan = plan
            if plan[1]:
                self.pending = key
                self.counts.pop(key, None)
                if plan[2]:
                    self.names.popitem(last=False)
        return True

    def completed(self, statement: _Statement, kind: int) -> None:
        if kind != _Libpq.ROWS:
            # A failed prepare, lost session, or invalidated result type can
            # leave server state uncertain. Drain the pipeline without replay.
            self.threshold = None
            statement.link.born = -math.inf
        if statement.plan[1]:
            if kind == _Libpq.ROWS:
                self.names[self.pending] = statement.plan[0]
            self.pending = None


# A receiver may customize adaptation only. Bolt calls those hooks directly.
_CURSOR_BINDING = frozenset(("_convert_query", "_query_cls", "mogrify"))
_CURSOR_MEMBERS = CLASS_METADATA | _CURSOR_BINDING | {"__parameters__", "__type_params__"}


def _cursor_hook(cursor: Any, database: Any, *, server: bool) -> str | None:
    backend = sys.modules[_BACKEND_MODULE]
    expected = getattr(backend, "ServerBindingCursor" if server else "Cursor", None)
    # Inspect the class before reading any cursor attributes. A proxy need
    # not implement row_factory or expose the underlying psycopg connection.
    if type(type(cursor)) is not type:
        return "a custom cursor"
    for owner in type(cursor).__mro__:
        if owner is expected:
            break
        if not vars(owner).keys() <= _CURSOR_MEMBERS:
            return "a custom cursor"
    else:
        return "a custom cursor"
    if any(type(key) is not str or key not in _CURSOR_BINDING for key in vars(cursor)):
        return "a custom cursor"
    if cursor.row_factory is not database.rows.tuple_row:
        return "a custom row factory"
    return None


def _positional_cursor(cursor: Any, database: Any, *, server: bool) -> Any:
    """Check the cursor's live conversion methods before bypassing psycopg."""
    backend = sys.modules[_BACKEND_MODULE]
    expected = getattr(backend, "ServerBindingCursor" if server else "Cursor", None)
    query_name = "PostgresQuery" if server else "PostgresClientQuery"
    query = getattr(sys.modules.get("psycopg._queries"), query_name, None)
    if type(cursor) is not expected or type(query) is not type:
        return None
    methods = ("_query_cls", "_convert_query") if server else ("_query_cls", "_convert_query", "mogrify")
    checks = [
        constants(vars(cursor), methods),
        constants(vars(database.adapt), Transformer=database.adapt.Transformer),
    ]
    # Pool connections outlive individual requests. A class override can appear
    # between two sends, including on an intermediate subclass in the MRO.
    for cls, names in (
        (expected, methods),
        (query, ("__init__", "convert", "dump", "_ensure_bytes", "validate_and_reorder_params")),
    ):
        remaining = set(names)
        for owner in cls.__mro__[:-1]:
            attrs = vars(owner)
            present = {name: attrs[name] for name in remaining if name in attrs}
            for name, value in present.items():
                if name == "_query_cls":
                    if value is not query:
                        return None
                    continue
                if type(value) is staticmethod:
                    value = value.__func__
                if type(value) is not FunctionType or not value.__globals__.get("__name__", "").startswith("psycopg."):
                    return None
            remaining.difference_update(present)
            checks.append(constants(attrs, remaining, **present))
            if not remaining:
                break
        if remaining:
            return None
    return _core._OrmGuard(checks).unchanged


class _Connection:
    """A loop connection, with its statements sent from Rust: see ``src/pg.rs``.

    psycopg owns the connection and adapts the parameters according to
    Django's binding mode. Its loaders handle results outside the native
    subset. Rust sends the statements and reads the results on
    the Tokio reactor. No Python code runs while a statement waits for the
    database.

    The connection is in the pipeline mode of libpq. Thus many statements can
    be in flight on it at one time: see ``_Pool.acquire``.
    """

    __slots__ = (
        "abandoned",
        "_bind_and_send",
        "_positional",
        "binding",
        "born",
        "call_later",
        "cancel_timer",
        "cancelling",
        "closed",
        "connection",
        "create_future",
        "cursor",
        "cursors",
        "database",
        "encoding",
        "idle_since",
        "in_flight",
        "loader_context",
        "native",
        "oids",
        "pool",
        "suspect",
        "transformer",
    )

    def __init__(self, pool: _Pool, cursor: Any, loop: asyncio.AbstractEventLoop) -> None:
        connection = cursor.connection
        pgconn = connection.pgconn
        database = pool.database
        self.pool = pool
        self.connection = connection
        self.database = database
        self.encoding = connection.info.encoding
        self.cursor = cursor
        self.binding = None
        if pool.settings_dict["OPTIONS"].get("server_side_binding") is True:
            self.binding = _Binding(cursor, pool)
        self.transformer = database.adapt.Transformer(cursor)
        # The column types that the loaders of ``transformer`` are for.
        self.oids: tuple[int, ...] | None = None
        self.create_future = loop.create_future
        self.call_later = loop.call_later
        # The loop time at which the connection opened.
        self.born = loop.time()
        # The loop time at which the connection became idle.
        self.idle_since = 0.0
        # The reads that have a place on this connection: see ``_Pool.acquire``.
        self.in_flight = 0
        # The statements in flight whose read stopped. No task waits for their results.
        self.abandoned = 0
        # True while Rust sends the cancel request of a statement. The connection takes no statement then.
        self.cancelling = False
        # The timer that closes the connection when the cancel request does not end, or None.
        self.cancel_timer: asyncio.TimerHandle | None = None
        # True after a result that can leave a transaction open: see ``_Pool.settle``.
        self.suspect = False
        # The cursors that the connection opened: see ``_Pool.declare``. Each cursor gets a name with its number.
        self.cursors = 0
        self.closed = False
        worker = type(loop) is WorkerLoop
        schedule = loop.call_soon if worker else _orm_runtime.scheduler(loop)
        # Choose Python scheduling for debug or instrumented loops when the connection opens.
        direct = worker and not loop.get_debug() and getattr(schedule, "__func__", None) is _WORKER_CALL_SOON
        self.loader_context, loader_guard = _loader_guard(cursor, database)
        self.native = _Libpq(
            pool.addresses,
            pgconn.pgconn_ptr,
            pgconn.socket,
            connection,
            schedule,
            _worker_result if direct else _deliver,
            _native_oids(cursor, self.encoding) if loader_guard is not None else [],
            not worker,
            loop._scheduler if direct else None,
            loader_guard,
        )

        self._bind_and_send = None
        if self.binding is None and self.encoding == "utf-8":
            self._positional = _positional_cursor(cursor, database, server=False)
            if self._positional:
                self._bind_and_send = partial(self.native.bind_and_send, cursor, database.adapt.Transformer)

    @property
    def bind_and_send(self) -> Any:
        if self._bind_and_send is not None and self._positional():
            return self._bind_and_send
        return None

    def merge(self, sql: Any, params: Any) -> bytes:
        # Since psycopg 3.3.11 the stock mogrify() skips _convert_query().
        # Use the same conversion hook as execute(), but respect custom mogrify.
        cursor = self.cursor
        mogrify = cursor.mogrify
        method = getattr(mogrify, "__func__", None)
        if (
            type(method) is FunctionType
            and method.__globals__.get("__name__") == "psycopg.client_cursor"
            and method.__qualname__ == "ClientCursorMixin.mogrify"
        ):
            previous = getattr(cursor, "_tx", _MISSING)
            cursor._tx = self.database.adapt.Transformer(cursor)
            try:
                return cursor._convert_query(sql, params).query
            finally:
                if previous is _MISSING:
                    del cursor._tx
                else:
                    cursor._tx = previous
        return mogrify(sql, params).encode(self.connection.info.encoding)

    def current_encoding(self) -> str:
        return self.connection.info.encoding

    def abandon(self, statement: _Statement) -> None:
        """The read of a statement in flight stopped. Ask the server to stop the statement, when that is safe.

        Without the request, the statement runs to its end and holds back the
        statements behind it. The server stops the statement that it runs when
        the request comes. With more statements in flight, that can be a
        statement of another read, so the connection sends no request then.
        With one statement, the connection takes no statement until the
        request ended: a late request would stop the next statement.

        The request opens a connection of its own and blocks, so Rust sends
        it from another thread, with no GIL. libpq sets no time limit for the
        request. A request that does not end keeps the connection out of
        use, so the connection closes after ``_CANCEL_SECONDS``.
        """
        statement.abandoned = True
        self.abandoned += 1
        if statement.fingerprint is not None:
            self.pool.read_samples.pop(statement.fingerprint, None)
            self.pool.short_links.pop(self, None)
        if self.in_flight == 1 and not self.cancelling and self.native.cancel(statement):
            self.cancelling = True
            self.cancel_timer = self.call_later(_CANCEL_SECONDS, self.pool.cancel_expired, self)

    def in_transaction(self) -> bool:
        """True when the server holds a transaction open. Call it with no statement in flight."""
        return self.connection.pgconn.transaction_status != self.database.pq.TransactionStatus.IDLE

    def close(self) -> None:
        """Close the connection. Rust makes no call on it after ``native.close()`` returns."""
        self.closed = True
        if self.cancel_timer is not None:
            self.cancel_timer.cancel()
            self.cancel_timer = None
        self.native.close()
        self.connection.pgconn.finish()


def _plain_sql(native: Any, sql: Any) -> bool:
    # Plain ASCII needs no encoding lookup. Even an empty tuple still
    # interprets percent escapes and raises for missing parameters.
    return type(native) is _Libpq and type(sql) is str and sql.isascii() and "%" not in sql


class _Statement:
    """One statement on a loop connection, and its result.

    ``CursorWrapper`` of Django uses this object as a cursor: ``execute``.
    """

    __slots__ = (
        "_loader_context",
        "abandoned",
        "fingerprint",
        "link",
        "pending",
        "plan",
        "query",
        "result",
        "rowcount",
        "waiter",
    )

    def __init__(self, link: _Connection, fingerprint: int | None = None) -> None:
        self.link = link
        self.fingerprint = fingerprint
        # The future of the result, or None until the statement went out.
        self.waiter: Any = None
        # True from the send until Rust gives the result.
        self.pending = False
        self.plan: tuple[int, bool, int] | None = None
        # True when the read stopped while the statement was in flight.
        self.abandoned = False
        # The statement with its parameters. Django logs it when the statement has an error.
        self.query: bytes | None = None
        self.result: Any = None

    def _capture_loaders(self) -> None:
        """Called before submission only if a loader was registered during binding."""
        link = self.link
        self._loader_context = _LoaderContext(link.database.adapt.AdaptersMap(link.cursor.adapters), link.connection)

    @property
    def _query(self) -> _Statement:
        # ``last_executed_query`` of Django reads ``cursor._query.query`` for the debug log.
        return self

    def execute(self, sql: Any, params: Any = None) -> None:
        """Send the statement. ``CursorWrapper.execute`` of Django calls this method, as for a cursor of psycopg.

        The method does not wait: ``wait`` gives the outcome. Code around
        ``CursorWrapper.execute`` thus gets the statement, and an error of
        its parameters, but no query time and no error of the database.

        Rust sends the statement with the extended query protocol, as psycopg
        does in the pipeline mode. Thus the string has one statement.
        """
        link = self.link
        native = link.native
        binding = link.binding
        if binding is None:
            waiter = sent = None
            if type(params) is tuple and type(sql) is str and (bind := link.bind_and_send) is not None:
                waiter = link.create_future()
                if params or not _plain_sql(native, sql):
                    sent = bind(sql, params, self)
                else:
                    self.query = sql.encode("ascii")
                    sent = native.query(self.query, self)
            if sent is None:
                if params is None and _plain_sql(native, sql) and link.bind_and_send is not None:
                    self.query = sql.encode("ascii")
                else:
                    self.query = native.exclusive(link.merge, sql, params)
                if waiter is None:
                    waiter = link.create_future()
                sent = native.query(self.query, self)
        else:
            if (
                (params is None or (type(params) is tuple and not params))
                and binding.layouts is not None
                and _plain_sql(native, sql)
                and binding.positional()
            ):
                # Retain the session's prepare threshold and statement names.
                bound = sql.encode("ascii"), (), (), ()
            else:
                bound = native.exclusive(binding.convert, sql, params)
            waiter = link.create_future()
            sent = binding.send(self, bound)
        if not sent:
            link.pool.fail(link)
            raise _StaleConnection("the connection ended")
        self.waiter = waiter
        self.pending = True

    async def wait(self) -> None:
        """Wait for the statement that ``execute`` sent, and raise its error."""
        waiter = self.waiter
        link = self.link
        database = link.database
        if waiter is None:
            # The code around ``CursorWrapper.execute`` did not call it. A cursor of psycopg then has no result.
            raise database.ProgrammingError("no result available")
        try:
            kind, first, second = await waiter
        except asyncio.CancelledError:
            if self.pending:
                link.abandon(self)
            raise
        if kind == _Libpq.ROWS:
            self.result = (first, second)
            return
        if kind == _Libpq.SERVER_ERROR:
            raise self._server_error(first, second)
        if kind == _Libpq.CONNECTION_ERROR:
            raise database.OperationalError(second)
        if kind == _Libpq.STALE:
            raise _StaleConnection(second)
        status = database.pq.ExecStatus(first)
        if status in (status.COMMAND_OK, status.EMPTY_QUERY):
            self.result = status
            self.rowcount = -1 if second is None else second
            return
        # The errors of psycopg for these results.
        if status in (status.COPY_OUT, status.COPY_IN, status.COPY_BOTH):
            # The connection stays in the COPY, and Rust ended it.
            link.pool.fail(link)
            raise database.ProgrammingError("COPY cannot be used with this method; use copy() instead")
        raise database.InternalError(f"unexpected result status from query: {status.name}")

    def fetchall(self) -> list[tuple[Any, ...]]:
        result = self.result
        link = self.link
        if type(result) is not tuple:
            if result is None:
                raise link.database.ProgrammingError("no result available")
            raise link.database.ProgrammingError(
                f"the last operation didn't produce records (result status: {result.name})"
            )
        self.result = None
        oids, rows = result
        if oids is None:
            return rows
        if link.native.refresh_loaders:
            transformer = link.native.exclusive(_fresh_transformer, self, oids)
        else:
            transformer = link.transformer
            if oids != link.oids:
                transformer.set_loader_types(oids, link.database.pq.Format.TEXT)
                link.oids = oids
        if type(rows) is not list:
            # Mixed batches keep only the columns for psycopg in each loader call.
            return rows.load_rows(transformer.load_sequence)
        return list(map(transformer.load_sequence, rows))

    def _server_error(self, fields: dict[int, bytes], message: bytes) -> Exception:
        """Return the psycopg error for an error of the server, as ``psycopg.errors.error_from_result`` makes it."""
        link = self.link
        errors = link.database.errors
        encoding = link.encoding
        if link.native.refresh_loaders and not link.closed:
            encoding = link.native.exclusive(link.current_encoding)
        state = fields.get(_SQLSTATE, b"").decode(encoding, "replace")
        try:
            error_class = errors.lookup(state)
        except KeyError:
            error_class = errors.get_base_exception(state)
        # libpq starts the message with the severity, and psycopg removes it.
        severity = fields.get(_SEVERITY)
        if severity and message.startswith(severity + b":"):
            message = message[len(severity) + 1 :]
        text = message.decode(encoding, "replace").strip() or "no error details available"
        return error_class(text, info=fields, encoding=encoding)


class _Declare(_Statement):
    """The statement that opens a cursor of the server for a query: see ``_Pool.declare``."""

    __slots__ = ("name",)

    def __init__(self, link: _Connection, name: str) -> None:
        super().__init__(link)
        self.name = name

    def execute(self, sql: Any, params: Any = None) -> None:
        # The statement of the server-side cursor that Django makes on a connection with ``AUTOCOMMIT``.
        # ``WITH HOLD`` keeps the cursor after the transaction of this statement.
        super().execute(f'DECLARE "{self.name}" NO SCROLL CURSOR WITH HOLD FOR {sql}', params)


class _Counters:
    """One set per pool. Only the worker that owns the pool changes it."""

    def __init__(self) -> None:
        self.immediate = 0
        self.pipelined = 0
        self.queued = 0
        self.cancelled = 0
        self.timeouts = 0
        self.wait_seconds = 0.0


def pool_stats(using: str = "default") -> dict[str, int | float] | None:
    """Take a snapshot of one database pool on the current worker loop.

    Return None outside a worker, before the first read or when counters are off.
    This call never opens a connection.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if type(loop) is not WorkerLoop:
        return None
    pool = loop._query_pools.get(using)
    if pool is None or pool.counters is None:
        return None
    return {
        **vars(pool.counters),
        "connections": len(pool.links),
        "idle": len(pool.idle),
        "in_flight": sum(link.in_flight for link in pool.links),
        "waiting": sum(not waiter.done() for waiter in pool.waiters),
    }


class _Pool:
    """The connections of one event loop to one database.

    Only the thread of the loop uses a pool, with one exception:
    ``close_connections`` runs on another thread when no request runs.

    Short reads can share a pipeline. Other reads take the connection
    that became idle last. With no idle connection, the pool opens one,
    up to the limit. At the limit, a read can still take a place in
    a pipeline. See ``acquire`` for the order of these choices.

    Rust checks an idle socket before it sends a query. This check
    saves the round trip of a ping. Unused connections stay idle and
    close after the idle time. The lifetime also limits their age.
    """

    __slots__ = (
        "addresses",
        "alias",
        "closed",
        "counters",
        "database",
        "expirer",
        "fastest",
        "idle",
        "layouts",
        "links",
        "opened",
        "opening_slots",
        "pg_version",
        "pipeline_depth",
        "preparing",
        "reaper",
        "read_samples",
        "short_links",
        "select_cache",
        "sentry_db_attrs",
        "settings_dict",
        "slow_after",
        "waiters",
        "waiting_since",
        "wrapped",
        "wrapper_class",
    )

    def __init__(
        self, alias: str, database: Any, addresses: dict[str, int], wrapper_class: type, settings_dict: dict[str, Any]
    ) -> None:
        self.alias = alias
        self.pipeline_depth = _pipeline_depth
        self.select_cache = SelectCache()
        self.layouts = None
        if settings_dict.get("OPTIONS", {}).get("server_side_binding") is True and hasattr(database.adapt, "PyFormat"):
            self.layouts = lru_cache(maxsize=128)(partial(_server_layout, (database.adapt.PyFormat.AUTO,)))
        self.database = database
        # The libpq functions that Rust calls.
        self.addresses = addresses
        # ``_connect`` opens each connection with this class and these settings.
        self.wrapper_class = wrapper_class
        self.settings_dict = settings_dict
        # Each open connection.
        self.links: list[_Connection] = []
        # The connections with no statement, in the order in which they became idle.
        self.idle: collections.deque[_Connection] = collections.deque()
        # The timer that closes idle connections, or None when no connection is idle.
        self.reaper: asyncio.TimerHandle | None = None
        # A waiter gets a connection with a place for its statement, or None when it must open a connection.
        # While a read waits, ``idle`` is empty. A short read can also
        # wait for a slot on a connection that is already opening.
        self.waiters: collections.deque[asyncio.Future[_Connection | None]] = collections.deque()
        # The loop time at which each waiter started to wait, in the order of ``waiters``.
        self.waiting_since: collections.deque[float] = collections.deque()
        # The timer that fails the waiters that waited for the acquire time, or None.
        self.expirer: asyncio.TimerHandle | None = None
        # The connections that are open, plus those that a read opens now.
        self.opened = 0
        # Spare slots on connections that short reads are opening.
        self.opening_slots = 0
        self.closed = False
        # The service time of the fastest statements, in seconds: see ``finished``.
        self.fastest = math.inf
        # A statement that is first on its connection for longer than this time is slow.
        self.slow_after = math.inf
        # Count short samples for each SQL fingerprint. A negative
        # count keeps a slow query on separate connections for longer.
        self.read_samples: collections.OrderedDict[int, int] = collections.OrderedDict()
        # Pipelines with only known short reads, and the time of their
        # last reply. Zero means that no reply has arrived yet.
        self.short_links: dict[_Connection, float] = {}
        # The server version, or None until the first connection opens.
        self.pg_version: int | None = None
        # True when a ``connection_created`` receiver installs an execute wrapper: see ``_database_on``.
        self.wrapped = False
        # Cached (attribute, value) pairs for Sentry DB spans, computed once per pool.
        self.sentry_db_attrs: tuple[tuple[str, Any], ...] | None = None
        self.counters = _Counters() if getattr(settings, "BOLT_ORM_POOL_STATS", False) else None
        # Reads that start together wait for one ``prepare``.
        self.preparing = asyncio.Lock()

    async def prepare(self) -> None:
        """Open the first connection. The first read of the pool calls this before it compiles.

        The connection gives the server version. It also shows if a receiver
        installs an execute wrapper on each connection.
        """
        async with self.preparing:
            if self.pg_version is None:
                # A connection with an execute wrapper does not come back: see ``_open``.
                with contextlib.suppress(_OnThread):
                    self.finished(await self.acquire())

    def record_read(self, link: _Connection, fingerprint: int, service: float | None) -> None:
        """Learn from unqueued statements. A long gap between replies can also identify a slow query."""
        if service is None or link.in_flight > 1:
            previous = self.short_links.get(link)
            if previous is not None:
                self.short_links[link] = now = time.monotonic()
                if service is None and previous and now - previous > 4 * _SLOW_MARGIN:
                    # A follower waits for other statements. Its time
                    # can disqualify it but cannot show that it is fast.
                    service = now - previous
        if service is None:
            return
        samples = self.read_samples
        count = samples.get(fingerprint, 0)
        if service > _SLOW_MARGIN:
            self.short_links.pop(link, None)
            if service > 4 * _SLOW_MARGIN:
                samples[fingerprint] = -_SHORT_COOLDOWN
            elif count > 0:
                del samples[fingerprint]
        elif count == _SHORT_SAMPLES:
            samples.move_to_end(fingerprint)
            return
        else:
            samples[fingerprint] = count + 1
        if len(samples) > _READ_HINTS:
            samples.popitem(last=False)

    async def acquire(self, short: bool = False) -> _Connection:
        """Return a connection with a place for one statement. ``finished`` gives the place back.

        The order of the choices:

        1. For measured short reads, a pipeline of other short reads.
        2. An idle connection.
        3. A new connection, below the limit of ``DJANGO_BOLT_LOOP_CONNECTIONS``.
        4. The connection with the fewest statements in flight, below the
           limit of ``DJANGO_BOLT_LOOP_PIPELINE_DEPTH``. The statement goes
           out behind those statements, and the server runs it after them.
           The read does not wait for a round trip of another read.
        5. The read waits in a queue, and fails after the acquire time.

        Choices 1 and 4 skip slow connections. Older waiters have
        first claim on any place that becomes available.
        """
        return self._available(short) or await self._acquire_busy(short)

    def _available(self, short: bool) -> _Connection | None:
        """Reserve an idle or short pipeline slot without creating a coroutine."""
        if short and self.short_links and not self.waiters:
            now = asyncio.get_running_loop().time()
            for link in self.short_links:
                if (
                    link.in_flight < self.pipeline_depth
                    and not link.abandoned
                    and not link.cancelling
                    and now - link.born <= _lifetime_seconds
                    and not link.native.stalled(self.slow_after)
                ):
                    if self.counters is not None:
                        self.counters.pipelined += 1
                    link.in_flight += 1
                    return link
        idle = self.idle
        if idle:
            now = asyncio.get_running_loop().time()
            while idle:
                link = idle.pop()
                if now - link.born <= _lifetime_seconds:
                    if self.counters is not None:
                        self.counters.immediate += 1
                    link.in_flight = 1
                    return link
                self.discard(link)
        return None

    async def _acquire_busy(self, short: bool) -> _Connection:
        """Open a connection, pick the least busy link, or queue behind older waiters."""
        loop = asyncio.get_running_loop()
        # Let a short burst share the next connection. Earlier waiters
        # have first claim on its spare slots. Open another connection
        # when demand exceeds those slots or the caller cannot queue.
        if self.opened < _connection_limit and (
            not short or self.opening_slots <= len(self.waiters) or _no_slot_wait.get()
        ):
            if self.counters is not None:
                self.counters.immediate += 1
            self.opened += 1
            return await self._open(loop, short)
        fewest = self.pipeline_depth
        # Older waiters have first claim on newly available slots. The
        # opening/completion callbacks will hand them out in FIFO order.
        # Avoid probing every busy socket again for each queued arrival.
        # An opening socket can take the next short burst. Avoid sending
        # that burst behind unknown work while the new socket opens.
        if fewest > 1 and not self.waiters and not (short and self.opened > len(self.links)):
            # Each connection has a statement in flight here.
            chosen = None
            slow_after = self.slow_after
            now = loop.time()
            for link in self.links:
                if (
                    link.in_flight < fewest
                    and not link.cancelling
                    and now - link.born <= _lifetime_seconds
                    and not link.native.stalled(slow_after)
                ):
                    chosen = link
                    fewest = link.in_flight
                    if fewest == 1:  # No idle connection was available.
                        break
            if chosen is not None:
                if not short:
                    self.short_links.pop(chosen, None)
                if self.counters is not None:
                    self.counters.pipelined += 1
                chosen.in_flight += 1
                return chosen
        # Fall back before sending when the caller could be holding a resource
        # needed by an in-flight query or connection opener.
        if _no_slot_wait.get():
            raise _OnThread
        waiter: asyncio.Future[_Connection | None] = loop.create_future()
        self.waiters.append(waiter)
        started = loop.time()
        self.waiting_since.append(started)
        counters = self.counters
        if counters is not None:
            counters.queued += 1
        if self.expirer is None:
            self.expirer = loop.call_later(_acquire_seconds, self._expire_waiters, loop)
        try:
            try:
                link = await waiter
            finally:
                if counters is not None:
                    counters.wait_seconds += loop.time() - started
        except asyncio.CancelledError:
            received = waiter.done() and not waiter.cancelled()
            if received and waiter.exception() is not None:
                # The queue already counted the timeout before the task resumed.
                raise
            if counters is not None:
                counters.cancelled += 1
            # A read that got its turn and then stops gives the turn to the next read.
            if received:
                taken = waiter.result()
                if taken is None:
                    self._closed_one()
                else:
                    self.finished(taken)
            raise
        if link is None:
            return await self._open(loop, short)
        return link

    def _next_waiter(self) -> asyncio.Future[_Connection | None] | None:
        """Take the read that waited longest out of the queue."""
        waiters = self.waiters
        waiting_since = self.waiting_since
        while waiters:
            waiter = waiters.popleft()
            waiting_since.popleft()
            if not waiter.done():
                return waiter
        return None

    def _expire_waiters(self, loop: asyncio.AbstractEventLoop) -> None:
        """Fail each waiter that waited for the acquire time. The oldest is first in ``waiters``."""
        waiters = self.waiters
        waiting_since = self.waiting_since
        expired = loop.time() - _acquire_seconds
        while waiters and (waiters[0].done() or waiting_since[0] <= expired):
            waiting_since.popleft()
            waiter = waiters.popleft()
            if not waiter.done():
                if self.opened < _connection_limit:
                    reason = "A loop connection was still opening."
                else:
                    reason = f"Each of the {_connection_limit} connections of {CONNECTIONS_VARIABLE} was in use."
                if self.counters is not None:
                    self.counters.timeouts += 1
                waiter.set_exception(
                    OperationalError(
                        f"No loop connection to the database {self.alias!r} came free in {_acquire_seconds:g} "
                        f"seconds. {reason}"
                    )
                )
        self.expirer = loop.call_later(waiting_since[0] - expired, self._expire_waiters, loop) if waiters else None

    async def _open(self, loop: asyncio.AbstractEventLoop, short: bool) -> _Connection:
        """Open one connection, with a place for the statement of the caller. ``opened`` counts it already."""
        # The connect runs to its end on its thread, also when this read stops.
        # A regular asyncio loop owns its own executor. A prefork server
        # must never submit to a Bolt worker pool inherited from its parent.
        connect = run_in_orm_executor if type(loop) is WorkerLoop else asyncio.to_thread
        opening = asyncio.ensure_future(connect(_connect, self.wrapper_class, self.settings_dict, self.alias))
        spare = self.pipeline_depth - 1 if short else 0
        self.opening_slots += spare
        try:
            own, django_cursor = await asyncio.shield(opening)
        except asyncio.CancelledError:
            opening.add_done_callback(self._close_unused)
            raise
        except BaseException:
            self._closed_one()
            raise
        finally:
            self.opening_slots -= spare
        try:
            if own.execute_wrappers:
                hook = "an execute wrapper"
            else:
                hook = _cursor_hook(
                    django_cursor,
                    self.database,
                    server=self.settings_dict["OPTIONS"].get("server_side_binding") is True,
                )
            link = _Connection(self, django_cursor, loop) if hook is None else None
        except BaseException:
            own.connection.pgconn.finish()
            self._closed_one()
            raise
        self.pg_version = own.pg_version
        if link is None:
            # A receiver can customize the connection after Django has read OPTIONS.
            # Row factories need the result metadata of a real psycopg cursor.
            if not self.wrapped:
                self.wrapped = True
                logger.info(
                    "The async ORM reads of the database %r use the ORM thread pool: "
                    "a connection_created receiver installs %s.",
                    self.alias,
                    hook,
                )
            own.connection.pgconn.finish()
            self._closed_one()
            # A receiver can install a hook after the first connection. The reads in
            # flight on the connections before end there, and then these connections close.
            self.close()
            raise _OnThread
        link.in_flight = 1
        self.links.append(link)
        # A connection for unknown work can open before one for short
        # reads. Leave those waiters their reserved places. Otherwise
        # give waiters the spare slots before the first round trip.
        if self.waiters and (short or not self.opening_slots):
            self._serve_waiters(link)
        return link

    def _close_unused(self, opening: asyncio.Future[tuple[Any, Any]]) -> None:
        """Close a connection that opened after its read stopped."""
        if not opening.cancelled() and opening.exception() is None:
            own, _django_cursor = opening.result()
            own.connection.pgconn.finish()
        self._closed_one()

    def finished(self, link: _Connection, kind: int = 0, service: float | None = None) -> None:
        """Give one place of ``link`` back: its statement has a result of ``kind``, or did not go out.

        ``service`` is the time that the database and the network took for a
        statement with no statement before it. The pool keeps the time of the
        fastest ones. A statement that is first on its connection for much
        longer than that time is slow, and ``acquire`` puts no statement
        behind it.
        """
        link.in_flight -= 1
        if service is not None:
            # A slow statement moves the time up by a small step, and a fast one moves it down at once.
            fastest = self.fastest * _FASTEST_DRIFT
            if service < fastest:
                fastest = service
            self.fastest = fastest
            self.slow_after = fastest * _SLOW_FACTOR + _SLOW_MARGIN
        if link.closed:
            return
        if kind >= _Libpq.CONNECTION_ERROR:
            # The connection ended, and Rust gives each of its statements this result.
            # A database restart also ends each idle connection.
            self.discard(link)
            self.discard_idle()
            return
        if kind:
            link.suspect = True
        self.settle(link)

    def settle(self, link: _Connection) -> None:
        """Find the next work of ``link`` after a statement or a cancel request ended."""
        if link.closed or link.cancelling:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        retired = self.closed or now - link.born > _lifetime_seconds
        if link.in_flight:
            if self.waiters and not retired:
                self._serve_waiters(link)
            return
        if self.short_links:
            self.short_links.pop(link, None)
        if link.suspect:
            # A result with no rows, or an error. A statement such as BEGIN leaves a
            # transaction open, and the next statement would run in it.
            link.suspect = False
            retired = retired or link.in_transaction()
        if retired:
            self.discard(link)
            return
        if self.waiters:
            self._serve_waiters(link)
            if link.in_flight:
                return
        link.idle_since = now
        self.idle.append(link)
        if self.reaper is None:
            self.reaper = loop.call_later(_idle_seconds, self._close_idle)

    def _serve_waiters(self, link: _Connection) -> None:
        """Give the free places of ``link`` to the reads that waited longest."""
        self.short_links.pop(link, None)
        places = self.pipeline_depth - link.in_flight
        # Giving back an unsent or cancelled reservation doesn't mean the
        # head of this pipeline made progress. Wait for it if still stalled.
        if places > 0 and link.in_flight and link.native.stalled(self.slow_after):
            return
        while places > 0:
            waiter = self._next_waiter()
            if waiter is None:
                return
            link.in_flight += 1
            places -= 1
            waiter.set_result(link)

    def _close_idle(self) -> None:
        """Close each connection that was idle for the idle time. The oldest is first in ``idle``."""
        idle = self.idle
        loop = asyncio.get_running_loop()
        expired = loop.time() - _idle_seconds
        while idle and idle[0].idle_since <= expired:
            self.discard(idle.popleft())
        self.reaper = loop.call_later(idle[0].idle_since - expired, self._close_idle) if idle else None

    def cancel_expired(self, link: _Connection) -> None:
        """The cancel request of ``link`` did not end in ``_CANCEL_SECONDS``: see ``_Connection.abandon``."""
        link.cancel_timer = None
        if not link.closed:
            logger.warning(
                "The cancel request of a loop query did not end in %g seconds. Its connection closes.", _CANCEL_SECONDS
            )
            self.discard(link)

    def fail(self, link: _Connection) -> None:
        """Close a connection that ended. The statements in flight on it get their results from Rust."""
        if not link.closed:
            self.discard(link)

    def discard(self, link: _Connection) -> None:
        """Close ``link``, which is not in ``idle``. This call does not wait, so a cancelled task can make it."""
        # During shutdown a cursor can finish on the loop while close() walks
        # its snapshot on another thread. Only the caller that removes the
        # connection closes it and returns its place.
        try:
            self.links.remove(link)
        except ValueError:
            if not self.closed or link.pool is not self:
                raise
            return
        self.short_links.pop(link, None)
        link.close()
        self._closed_one()

    def discard_idle(self) -> None:
        idle = self.idle
        while idle:
            self.discard(idle.pop())

    def close(self) -> None:
        """Close each connection with no read in flight. The other connections close when their reads end: see ``settle``.

        A statement whose read stopped does not keep its connection open.
        """
        self.closed = True
        self.idle.clear()
        for link in list(self.links):
            if link.in_flight == link.abandoned:
                self.discard(link)
        for name in ("reaper", "expirer"):
            timer = getattr(self, name)
            if timer is not None:
                timer.cancel()
                setattr(self, name, None)

    def _closed_one(self) -> None:
        """A connection closed, or did not open. The read that waited longest opens one in its place."""
        waiter = self._next_waiter()
        if waiter is None:
            self.opened -= 1
        else:
            waiter.set_result(None)

    async def fetch(self, wrapper: Any, sql: str, params: Any) -> list[tuple[Any, ...]]:
        """Run one read and return its rows. ``wrapper`` is the connection wrapper of Django for this request.

        The statement goes through ``CursorWrapper.execute`` of Django, so a
        tool that replaces that method gets each statement of the loop: see
        ``_Statement.execute``. With ``wrapper.queries_logged``,
        ``connection.queries`` and the ``django.db.backends`` logger get the
        query, as with the cursor of Django.

        A database restart ends each idle connection of the pool. Rust finds
        such a connection before it sends the statement. The pool then closes
        its idle connections, which are of the same age, and the read takes
        another connection.

        A connection that ends after the send fails each read in flight on
        it. The database can have run their statements, so the pool does not
        send them again.
        """
        if params and not can_bind(params, self.database):
            raise _OnThread
        database_error = self.database.Error
        fingerprint = None
        short = False
        if self.pipeline_depth > 1 and _connection_limit > 1 and type(sql) is str and sql.startswith("SELECT "):
            fingerprint = hash(sql)
            short = self.read_samples.get(fingerprint) == _SHORT_SAMPLES
        while True:
            link = self._available(short) or await self._acquire_busy(short)
            if short and link.in_flight == 1:
                self.short_links[link] = 0.0
            statement = _Statement(link, fingerprint)
            try:
                await _send(statement, wrapper, sql, params)
                return statement.fetchall()
            except _StaleConnection:
                continue
            except database_error as error:
                raise _django_error(self.database, error) from error
            finally:
                if statement.waiter is None:
                    # The statement did not go out, so no result gives its place back.
                    self.finished(link)

    async def command(self, wrapper: Any, sql: str, params: Any) -> int | None:
        """Execute one autocommit command. Never replay a command after sending it."""
        if params and not can_bind(params, self.database):
            return None
        try:
            link = self._available(False) or await self._acquire_busy(False)
        except _OnThread:
            return None  # Nothing was sent. Django can still perform the write.
        return await self._execute_on(link, wrapper, sql, params, rows=False)

    async def insert(self, wrapper: Any, sql: str, params: Any) -> list[tuple[Any, ...]] | None:
        """Execute one INSERT RETURNING without retrying on connection failure."""
        if params and not can_bind(params, self.database):
            return None
        try:
            link = self._available(False) or await self._acquire_busy(False)
        except _OnThread:
            return None  # Nothing was sent. Django can still perform the write.
        return await self._execute_on(link, wrapper, sql, params, rows=True)

    async def _execute_on(
        self,
        link: _Connection,
        wrapper: Any,
        sql: str,
        params: Any,
        *,
        rows: bool,
        queue: list[_Statement] | None = None,
    ) -> Any:
        """Use one reserved slot on this link, including for transaction control."""
        statement = _Statement(link)
        try:
            if queue is not None:
                # The owner sends a bounded group in order before the first
                # wait. Instrumented queries always take the normal path.
                CursorWrapper(statement, wrapper).execute(sql, params)
                queue.append(statement)
                return
            await _send(statement, wrapper, sql, params)
            if rows:
                return statement.fetchall()
            if type(statement.result) is tuple:
                return len(statement.result[1])
            return statement.rowcount
        except _StaleConnection as error:
            raise OperationalError(str(error)) from error
        except self.database.Error as error:
            raise _django_error(self.database, error) from error
        finally:
            if statement.waiter is None:
                self.finished(link)

    async def declare(self, wrapper: Any, sql: str, params: Any) -> tuple[_Connection, str]:
        """Open a cursor of the server for one read, and return its connection and its name.

        Only the connection of a cursor can read it. Thus the cursor keeps
        one place on its connection until ``close_cursor``. The connection
        then does not close between two chunks. Other reads use the other
        places of the connection.

        The statement goes through ``CursorWrapper.execute`` of Django, as in ``fetch``.
        """
        database_error = self.database.Error
        while True:
            link = self._available(False) or await self._acquire_busy(False)
            link.cursors += 1
            name = f"_bolt_curs_{link.cursors}"
            statement = _Declare(link, name)
            # The place from ``acquire`` is the place of the cursor. Each statement takes one more place.
            link.in_flight += 1
            try:
                await _send(statement, wrapper, sql, params)
                return link, name
            except _StaleConnection:
                self.finished(link)
                continue
            except database_error as error:
                # The server made no cursor.
                self.finished(link)
                raise _django_error(self.database, error) from error
            except BaseException:
                if statement.waiter is None:
                    self.finished(link)
                else:
                    # The read stopped, and the server can still make the cursor.
                    self.close_cursor(link, name)
                raise
            finally:
                if statement.waiter is None:
                    # The statement did not go out, so no result gives its place back.
                    self.finished(link)

    async def fetch_cursor(self, link: _Connection, name: str, size: int) -> list[tuple[Any, ...]]:
        """Return the next ``size`` rows of a cursor of ``declare``, or fewer rows at its end."""
        if link.closed:
            raise OperationalError("the connection of the cursor ended")
        statement = _Statement(link)
        link.in_flight += 1
        try:
            statement.execute(f'FETCH FORWARD {size} FROM "{name}"')
            await statement.wait()
            return statement.fetchall()
        except _StaleConnection as error:
            # Another connection does not have the cursor.
            raise OperationalError(str(error)) from error
        except self.database.Error as error:
            raise _django_error(self.database, error) from error
        finally:
            if statement.waiter is None:
                self.finished(link)

    def close_cursor(self, link: _Connection, name: str) -> None:
        """Close a cursor of ``declare``, and give its place back when the server closed it.

        This call does not wait, so a read that stops can make it. The
        statement goes out behind the statements in flight of the cursor.
        """
        if not link.closed:
            statement = _Statement(link)
            link.in_flight += 1
            try:
                statement.execute(f'CLOSE "{name}"')
            except Exception:
                # Release the place taken for CLOSE; the fall-through below releases the cursor's place.
                self.finished(link)
            else:
                statement.waiter.add_done_callback(lambda _waiter: self.finished(link))
                return
        self.finished(link)


class _SentryAttrRecorder:
    """Capture static Sentry DB span attributes once per ``_Pool``."""

    __slots__ = ("attrs",)

    def __init__(self) -> None:
        self.attrs: list[tuple[str, Any]] = []

    def set_attribute(self, key: str, value: Any) -> None:
        self.attrs.append((key, value))

    def set_data(self, key: str, value: Any) -> None:
        self.attrs.append((key, value))


class _SentryDbTarget:
    """Pair the Django wrapper with the live psycopg3 connection for ``_set_db_data``."""

    __slots__ = ("connection", "db")

    def __init__(self, db: Any, connection: Any) -> None:
        self.db = db
        self.connection = connection


def _sentry_db_attrs(pool: _Pool, wrapper: Any, link: _Connection, integration: Any) -> tuple[tuple[str, Any], ...]:
    """Return cached Sentry DB span attributes for ``pool``, computing them once."""
    attrs = pool.sentry_db_attrs
    if attrs is None:
        recorder = _SentryAttrRecorder()
        integration._set_db_data(recorder, _SentryDbTarget(wrapper, link.connection))
        attrs = pool.sentry_db_attrs = tuple(recorder.attrs)
    return attrs


def _sentry_is_on() -> bool:
    """Return True when the Sentry SDK records the queries of Django in this process."""
    sdk = sys.modules.get("sentry_sdk")
    integration = sys.modules.get("sentry_sdk.integrations.django")
    if sdk is None or integration is None:
        return False
    return sdk.get_client().get_integration(integration.DjangoIntegration) is not None


@contextlib.contextmanager
def _sentry_span(statement: _Statement, wrapper: Any, sql: str, params: Any) -> Any:
    """Make the query span of Sentry around one statement and its result.

    Sentry makes this span in its replacement of ``CursorWrapper.execute``.
    On the event loop, that method returns before the query runs. This
    function makes the same span with the functions of Sentry, and it ends
    after the result. The span thus has the time and the error of the query.
    """
    integration = sys.modules["sentry_sdk.integrations.django"]
    tracing = sys.modules["sentry_sdk.tracing_utils"]
    capture_internal = sys.modules["sentry_sdk.utils"].capture_internal_exceptions
    link = statement.link
    with tracing.record_sql_queries(
        cursor=statement,
        query=sql,
        params_list=params,
        paramstyle="format",
        executemany=False,
        span_origin=integration.DjangoIntegration.origin_db,
    ) as span:
        set_attr = getattr(span, "set_attribute", None) or span.set_data
        for key, value in _sentry_db_attrs(link.pool, wrapper, link, integration):
            set_attr(key, value)
        try:
            yield
        finally:
            # A span of the span streaming gets its source before it ends, also on DB errors.
            with capture_internal():
                tracing.add_query_source(span)
    if getattr(span, "timestamp", None) is not None:
        # A span of a transaction gets its source after it ends, as in Sentry.
        with capture_internal():
            tracing.add_query_source(span)


class _DjdtParamDecoder:
    """Thin shim so ``NormalCursorMixin._decode`` can recurse on ``self._decode``."""

    __slots__ = ("_decode",)

    def __init__(self, decode: Any) -> None:
        self._decode = lambda param: decode(self, param)


_djdt_decoder: _DjdtParamDecoder | None = None


def _record_djdt_query(
    panel: Any, statement: _Statement, wrapper: Any, sql: Any, params: Any, duration_ms: float
) -> None:
    """Record one loop read into Django Debug Toolbar's ``SQLPanel``."""
    global _djdt_decoder
    from debug_toolbar import settings as dt_settings  # noqa: PLC0415
    from debug_toolbar.panels.sql.tracking import DDT_MODELS, NormalCursorMixin, allow_sql  # noqa: PLC0415
    from debug_toolbar.utils import get_stack_trace, get_template_info  # noqa: PLC0415

    if not allow_sql.get():
        return
    link = statement.link
    conn = link.connection
    if not isinstance(sql, str):
        sql_str = sql.decode("utf-8") if isinstance(sql, bytes) else sql.as_string(conn)
    else:
        sql_str = sql
    if dt_settings.get_config()["SKIP_TOOLBAR_QUERIES"] and any(table in sql_str for table in DDT_MODELS):
        return
    if _djdt_decoder is None:
        _djdt_decoder = _DjdtParamDecoder(NormalCursorMixin._decode)
    decoded_params = None
    with contextlib.suppress(TypeError):
        decoded_params = _djdt_decoder._decode(params)
    panel.record(
        vendor="postgresql",
        alias=wrapper.alias,
        sql=wrapper.ops.last_executed_query(statement, sql_str, params),
        duration=duration_ms,
        raw_sql=sql_str,
        params=decoded_params,
        stacktrace=get_stack_trace(skip=2),
        template_info=get_template_info(),
        trans_id=None,
        trans_status=link.database.pq.TransactionStatus.IDLE,
        iso_level=conn.isolation_level,
    )


def _send(statement: _Statement, wrapper: Any, sql: str, params: Any) -> Coroutine[Any, Any, None]:
    """Send through Django's cursor. Only instrumentation needs to wrap the wait."""
    cursor = CursorWrapper(statement, wrapper)
    djdt_panel = _djdt_sql_panel.get() if _djdt_enabled else None
    if _query_span is None and djdt_panel is None and not wrapper.queries_logged:
        cursor.execute(sql, params)
        return statement.wait()
    return _send_traced(statement, wrapper, sql, params, cursor, djdt_panel)


async def _send_traced(
    statement: _Statement, wrapper: Any, sql: str, params: Any, cursor: CursorWrapper, djdt_panel: Any
) -> None:
    """Keep Django query logging, Sentry and the Debug Toolbar active through completion."""
    with contextlib.ExitStack() as stack:
        execute = cursor.execute
        if wrapper.queries_logged:
            record = getattr(wrapper, "_bolt_record_query", None)
            if record is None:
                stack.enter_context(
                    CursorDebugWrapper(statement, wrapper).debug_sql(sql, params, use_last_executed_query=True)
                )
            else:
                record(statement, sql, params)
        if _query_span is not None:
            stack.enter_context(_query_span(statement, wrapper, sql, params))
            # ``CursorWrapper.execute`` is the method of Sentry, which would make one more span for the send only.
            execute = cursor._execute
        if djdt_panel is not None:
            started = time.perf_counter()
            try:
                execute(sql, params)
                await statement.wait()
            finally:
                duration_ms = (time.perf_counter() - started) * 1000.0
                _record_djdt_query(djdt_panel, statement, wrapper, sql, params, duration_ms)
        else:
            execute(sql, params)
            await statement.wait()


def _django_error(database: Any, error: Exception) -> Exception:
    """Return the ``django.db`` error for a psycopg error, as ``DatabaseErrorWrapper`` does."""
    for django_type in _DJANGO_ERRORS:
        if isinstance(error, getattr(database, django_type.__name__)):
            return django_type(*error.args)
    return error


class _Database(NamedTuple):
    """Pair a shared pool with the Django wrapper of one operation. Never cache this pair."""

    pool: _Pool | _orm_transaction._TransactionPool
    wrapper: Any


def _new_pool(loop: asyncio.AbstractEventLoop, alias: str, wrapper: Any) -> _Pool | None:
    """Make the pool of ``loop`` for ``alias``, or return None for a database whose reads stay on threads."""
    database = wrapper.Database
    # psycopg 2 has no async connection.
    if type(wrapper).__module__ not in _BACKEND_MODULES or getattr(database, "AsyncClientCursor", None) is None:
        return None
    settings_dict = wrapper.settings_dict
    addresses = None
    if not settings_dict["AUTOCOMMIT"]:
        # Each read of a thread is then in the transaction of that thread.
        reason = "AUTOCOMMIT is off"
    elif "cursor_factory" in settings_dict["OPTIONS"]:
        # A custom cursor can change parameter binding or result handling.
        reason = "OPTIONS has a cursor_factory"
    elif (
        factory := settings_dict["OPTIONS"].get("row_factory")
    ) is not None and factory is not database.rows.tuple_row:
        reason = "OPTIONS has a custom row_factory"
    else:
        addresses = _libpq_addresses(database)
        # The pipeline mode needs libpq 14.
        reason = f"the {database.pq.__impl__} implementation of psycopg does not give the libpq functions of Bolt"
    if addresses is None:
        logger.info("The async ORM reads of the database %r use the ORM thread pool: %s.", alias, reason)
        return None
    options = settings_dict["OPTIONS"]
    if "pool" in options:
        # The connection pool of Django wants each connection back. A loop connection closes.
        settings_dict = {**settings_dict, "OPTIONS": {key: value for key, value in options.items() if key != "pool"}}
    pool = _Pool(alias, database, addresses, type(wrapper), settings_dict)
    logger.info("The async ORM reads of the database %r run on the event loop.", alias)
    if type(loop) is WorkerLoop:
        with _loops_lock:
            if loop not in _loops:
                _loops.append(loop)
    return pool


def _loop_for_reads(*, check_affinity: bool = True) -> asyncio.AbstractEventLoop | None:
    """Return the event loop of this thread when a read can run on it, or None.

    A read uses a thread in these conditions:

    - The loop is outside a Bolt worker and django_bolt.orm is not installed.
    - The request has Django middleware. Its lane keeps state for the
      request, such as the schema of a tenant.
    - Sync code called the coroutine with ``async_to_sync``. Django's method
      then runs on the thread of that code, with its transaction.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    worker = type(loop) is WorkerLoop
    if not worker and not _orm_runtime.installed:
        return None
    if in_lane_mode():
        return None
    context = _thread_sensitive_context.get(None)
    if context is not None:
        if worker:
            if not (_djdt_enabled and _allow_loop_reads.get()):
                return None
        elif not getattr(context, "_bolt_django_request", False):
            return None
    if _orm_runtime.has_executor():
        return None
    if (
        not worker
        and check_affinity
        and _orm_runtime.affinity(context).active
        and _orm_transaction.active_atomic() is None
    ):
        return None
    return loop


def _database_on(loop: asyncio.AbstractEventLoop, alias: str) -> _Database | None:
    """Check the current wrapper once. Keep it with the pool for compilation and execution.

    A read uses a thread in these conditions:

    - The database is not PostgreSQL with psycopg 3, Django's backend,
      and ``AUTOCOMMIT``.
    - The connection of the thread is in a transaction. The test client gives
      the handlers such a connection, and only it has the rows of the test.
    - The connection has an execute wrapper. A wrapper is sync code around the
      query: it measures the time of the query and gets its error. On the
      event loop, the wrapper would return before the query runs.
    """
    tx = _orm_transaction.active_atomic()
    if tx is not None:
        pool = tx.orm_pool
        if pool.alias != alias:
            raise TransactionManagementError(f"Expected the atomic transaction database {pool.alias!r}.")
    else:
        pools = loop._query_pools if type(loop) is WorkerLoop else _orm_runtime.pools_for(loop)
        pool = pools.get(alias, _MISSING)
    if pool is _MISSING:
        wrapper = connections[alias]
        pool = pools[alias] = _new_pool(loop, alias, wrapper)
        if pool is None:
            return None
    else:
        # A known fallback needs no request wrapper on the loop.
        if pool is None or pool.wrapped:
            return None
        wrapper = connections[alias]
    if (
        wrapper.in_atomic_block
        or wrapper.needs_rollback
        or wrapper.execute_wrappers
        or (wrapper.connection is not None and not wrapper.autocommit)
    ):
        return None
    if wrapper.features.uses_server_side_binding and (
        wrapper.queries_logged or (_djdt_enabled and _djdt_sql_panel.get() is not None)
    ):
        # Django's last_executed_query() uses a synchronous cursor to render
        # bound parameters for the debug log.
        return None
    return _Database(pool, wrapper)


def _query_database(queryset: QuerySet) -> _Database | None:
    """Resolve the database for a query that builds no model instances.

    None is for each condition of ``_loop_for_reads`` and of ``_database_on``, and
    for a database router that queries. Django's method runs the router on a thread.
    """
    loop = _loop_for_reads()
    if loop is None:
        return None
    try:
        # Without ``using()``, the database router gives the database.
        alias = queryset.db
    except SynchronousOnlyOperation:
        return None
    return _database_on(loop, alias)


def _row_database(queryset: QuerySet) -> _Database | None:
    """Resolve the database for a read that builds rows, or return None for Django's own method.

    Django's method runs the sync ORM on a thread, with the connection of
    Django. A read needs it in these conditions:

    - The QuerySet has custom prefetch behavior.
    - The class of the QuerySet has its own ``_fetch_all``, or the QuerySet
      has an iterable class that is not of Django. Such code can query.
    - The code that builds a row of this model queried before: see ``_fetch_all``.
    - Each condition of ``_query_database``.
    """
    if queryset._prefetch_related_lookups and type(queryset)._prefetch_related_objects is not _django_prefetch:
        return None
    if type(queryset)._fetch_all is not _django_fetch_all or queryset._iterable_class.__module__ != _ITERABLES_MODULE:
        return None
    # Django calls custom row hooks once for the entire result, even for
    # an empty result or a cursor that returns several chunks.
    if queryset.model in _models_on_threads or not standard_row_hooks():
        return None
    return _query_database(queryset)


def _prepare_wrapper(pool: _Pool, wrapper: Any) -> bool:
    """Prepare the connection wrapper of this request for a read of ``pool``.

    On an event loop thread, Django keeps one connection wrapper for each
    request, so each read prepares the wrapper of its request.

    Returns False when the first connection of the pool shows that the reads
    must use threads: see ``_Pool.prepare``.
    """
    if pool.wrapped:
        return False
    # The compile step reads the server version for some expressions. Without
    # this value, the wrapper would open a sync connection to read it.
    wrapper.__dict__.setdefault("pg_version", pool.pg_version)
    return True


async def _prepare(pool: _Pool, wrapper: Any) -> bool:
    if pool.pg_version is None:
        await pool.prepare()
    return _prepare_wrapper(pool, wrapper)


async def fetch(alias: str, sql: str, params: Any) -> list[tuple[Any, ...]] | None:
    """Run one read statement of the framework on the event loop, and return its rows.

    Returns None for a read that must use the ORM thread pool (see
    ``_database_on``). Call this function only when ``enabled`` is true.
    """
    loop = _loop_for_reads()
    database = _database_on(loop, alias) if loop is not None else None
    if database is None:
        return None
    pool, wrapper = database
    if not await _prepare(pool, wrapper):
        return None
    try:
        return await pool.fetch(wrapper, sql, params)
    except _OnThread:
        return None


@contextlib.asynccontextmanager
async def _transaction_session(using: str) -> Any:
    """Lease an exclusive connection until the transaction has finished.

    A separate pool with depth one prevents unrelated statements from
    entering the transaction. The lease holds its slot across awaits.
    """
    loop = _loop_for_reads() if enabled else None
    if loop is None or (database := _database_on(loop, using)) is None:
        raise NotSupportedError(
            "A loop transaction requires an eligible PostgreSQL connection on a Bolt worker or django_bolt.orm."
        )
    wrapper = database.wrapper
    key = ("transaction", using)
    pools = loop._query_pools if type(loop) is WorkerLoop else _orm_runtime.pools_for(loop)
    if key not in pools:
        pool = _new_pool(loop, using, wrapper)
        if pool is None:
            raise NotSupportedError("This database does not support loop transactions.")
        pool.pipeline_depth = 1
        pools[key] = pool
    pool = pools[key]
    if pool.wrapped or pool.closed:
        raise NotSupportedError("This database cannot run loop transactions.")
    try:
        link = pool._available(False) or await pool._acquire_busy(False)
    except _OnThread as error:
        raise NotSupportedError("A synchronous wrapper prevents loop transactions.") from error

    async def session(sql: str, params: Any = None, *, rows: bool = False) -> Any:
        if link.closed:
            raise OperationalError("The transaction connection closed.")
        # The normal result callback releases this extra slot. Keep the lease.
        link.in_flight += 1
        try:
            return await pool._execute_on(link, wrapper, sql, params, rows=rows)
        except asyncio.CancelledError:
            # A cancelled query can still be in flight. Closing the session
            # rolls back without ever lending it to the next transaction.
            pool.fail(link)
            raise

    async def batch(statements: list, *, rows: bool) -> list:
        """Pipeline only precompiled ORM writes within a confirmed BEGIN."""
        results = []
        depth = min(_pipeline_depth, DEFAULT_PIPELINE_DEPTH)
        if depth == 1 or len(statements) == 1 or wrapper.queries_logged or _query_span is not None or _djdt_enabled:
            return [await session(sql, params, rows=rows) for sql, params in statements]
        for start in range(0, len(statements), depth):
            queue: list[_Statement] = []
            try:
                send_error = None
                for sql, params in statements[start : start + depth]:
                    try:
                        if link.closed:
                            raise OperationalError("The transaction connection closed.")
                        link.in_flight += 1
                        await pool._execute_on(link, wrapper, sql, params, rows=rows, queue=queue)
                    except Exception as exc:
                        # A local adaptation error must not mask an earlier
                        # constraint failure still in flight on the server.
                        send_error = exc
                        break
                # The native driver consumes every reply in FIFO order. On
                # error the lease stays exclusive through ROLLBACK, which
                # runs behind all outstanding statements on this same link.
                for statement in queue:
                    await statement.wait()
                    results.append(statement.fetchall() if rows else statement.rowcount)
                if send_error is not None:
                    raise send_error
            except asyncio.CancelledError:
                pool.fail(link)
                raise
            except _StaleConnection as error:
                raise OperationalError(str(error)) from error
            except pool.database.Error as error:
                raise _django_error(pool.database, error) from error
        return results

    try:
        yield session, pool, batch
    except BaseException:
        pool.fail(link)
        raise
    finally:
        if not link.closed:
            link.suspect = True
            pool.finished(link)


async def _compiled(pool: _Pool, compiler: Any) -> Any:
    """Compile the query of ``compiler`` and return its statement and its parameters.

    Returns ``()`` for a query that can match nothing: ``execute_sql`` gives
    no rows for it. Returns None when the read must use a thread: the pool
    found that after its first connection, or an expression needed the
    database to compile. The thread path gives such an expression a connection.
    """
    leased = isinstance(pool, _orm_transaction._TransactionPool)
    # Django's none() can elide the entire statement. Preserve validation,
    # including aggregate defaults, without opening a cold pool for it.
    defer = pool.pg_version is None and compiler.elide_empty and has_empty_predicate(compiler.query)
    if not defer and not await _prepare(pool, compiler.connection):
        return None
    try:
        native = _orm_resolved.compile_statement(compiler, in_transaction=leased)
        if native is not None:
            sql, params = native
        elif (
            _orm_resolved.enabled()
            and not leased
            and type(compiler.connection).__module__ == _BACKEND_MODULE
            and _orm_intercept._ordinary_backend(compiler.connection)
        ):
            # A user SQL hook may open a cursor or require a thread-local
            # adapter. Let the owner compile it once, before dispatch.
            return None
        else:
            if leased:
                _orm_resolved.expose_transaction(compiler)
            sql, params = pool.select_cache.compile(compiler)
    except EmptyResultSet:
        return ()
    except SynchronousOnlyOperation:
        return None
    if not sql:
        return ()
    if defer and not await _prepare(pool, compiler.connection):
        return None
    return sql, params


async def _all_columns(pool: _Pool, compiler: Any) -> Any:
    """Return the rows of the query of ``compiler`` from the database, with each column of the statement.

    Returns None when the read must use a thread: see ``_compiled``.
    """
    statement = await _compiled(pool, compiler)
    if not statement:
        return statement
    try:
        return await pool.fetch(compiler.connection, *statement)
    except _OnThread:
        return None


async def _rows(pool: _Pool, compiler: Any) -> Any:
    """Return the rows of the query of ``compiler``, as ``execute_sql`` gives them, or None: see ``_all_columns``."""
    rows = await _all_columns(pool, compiler)
    if rows and compiler.has_extra_select:
        # ``execute_sql`` removes the columns that the query selects only to order the rows.
        count = compiler.col_count
        rows = [row[:count] for row in rows]
    return rows


def _build(queryset: QuerySet, compiler: Any, rows: Any, alias: str, **options: Any) -> list[Any]:
    """Build the result of ``queryset`` from database rows and Django's compiler metadata.

    ``compiler`` is the compiler that gave the statement of the rows.
    ``options`` are the arguments of the iterable class.
    """
    # An empty IN lookup can short-circuit before Django sets col_count.
    if not rows:
        return []
    # Standard tuple projections only use results_iter. Pass the already
    # fetched rows directly, retaining field converters and composite keys.
    if queryset._iterable_class is FlatValuesListIterable and standard_iterator(FlatValuesListIterable):
        return [row[0] for row in compiler.results_iter((rows,))]
    if queryset._iterable_class is ValuesListIterable and standard_iterator(ValuesListIterable):
        return list(compiler.results_iter((rows,), tuple_expected=True))
    if queryset._iterable_class is ModelIterable:
        if compiler.query.combinator and len(rows[0]) > compiler.col_count:
            # Compound ORDER BY expressions can add columns to every
            # operand. ModelIterable only uses the visible select positions.
            rows = [row[: compiler.col_count] for row in rows]
        objects = model_rows(queryset, compiler, rows, alias)
        if objects is not None:
            return objects
    query = queryset.query
    if queryset._iterable_class is ValuesIterable and standard_iterator(ValuesIterable):
        # The projection can interleave fields and expressions. Django's
        # compiler still performs all conversions and packs composite keys.
        if query.selected:
            names = list(query.selected)
            if query.combinator:
                # ValuesIterable takes the unique selection keys before
                # the compiler appends hidden columns to the projection.
                names = names[: compiler.col_count]
        else:
            names = [*query.extra_select, *query.values_select, *query.annotation_select]
        indexes = range(len(names))
        return [{names[i]: row[i] for i in indexes} for row in compiler.results_iter((rows,))]
    # The iterable class asks the query for a compiler and the compiler for
    # the rows. Give it this compiler, which has the rows.
    compiler.execute_sql = lambda *_args, **_kwargs: (rows,)
    query.get_compiler = lambda *_args, **_kwargs: compiler
    # The iterable class reads ``queryset.db`` for the instances that it builds.
    database_of_the_queryset = queryset._db
    queryset._db = alias
    try:
        return list(queryset._iterable_class(queryset, **options))
    finally:
        queryset._db = database_of_the_queryset
        del query.get_compiler


def _remember_thread_model(queryset: QuerySet, compiler: Any, error: SynchronousOnlyOperation) -> None:
    if type(compiler.connection).__module__ == _POSTGIS_MODULE:
        # Only a failed lookup of the SRID itself is transient. A signal or a
        # model hook can query even when the read has spatial annotations.
        fields = sys.modules.get("django.contrib.gis.db.models.fields")
        lookup = getattr(fields, "get_srid_info", None)
        code = getattr(lookup, "__code__", None)
        trace = error.__traceback__
        while trace is not None:
            if trace.tb_frame.f_code is code:
                return
            trace = trace.tb_next
    _models_on_threads.add(queryset.model)


async def _load_related(queryset: QuerySet) -> None:
    if queryset._result_cache is not None:
        return
    database = _row_database(queryset)
    if database is None:
        _orm_transaction.allow_fallback()
        await SyncToAsync(queryset._fetch_all)()
    else:
        await _fetch_all(queryset, database)


async def _prefetch(objects: list, lookups: tuple, *, cursor_open: bool = False) -> None:
    if not objects:
        return
    if not cursor_open:
        await prefetch(objects, lookups, _load_related)
        return
    if _connection_limit == _pipeline_depth == 1:
        await _orm_transaction.fallback(aprefetch_related_objects, objects, *lookups)
        return
    token = _no_slot_wait.set(True)
    try:
        await prefetch(objects, lookups, _load_related)
    finally:
        _no_slot_wait.reset(token)


def _build_native(
    queryset: QuerySet,
    shape: tuple[str, ...] | type[tuple] | RowShape | ProjectedRows,
    rows: list,
    database: _Database,
) -> list | Coroutine[Any, Any, list]:
    """Build rows inline. Only a new hook requires an asynchronous fallback."""
    pool, wrapper = database
    # Keep the converted rows for a late signal receiver. A user decoder
    # that appeared during I/O must run on the worker with the raw rows.
    if type(shape) is ConvertedRows:
        decoded = shape.decode(rows, wrapper, True)
        if decoded is None:
            return _build_with_hooks(queryset, shape, rows, pool)
        shape, rows = shape.shape, decoded
    items = native_rows(queryset, shape, rows, pool.alias, defer_hooks=True)
    if items is not None:
        return items
    return _build_with_hooks(queryset, shape, rows, pool)


async def _build_with_hooks(queryset, shape, rows, pool):
    # A receiver can connect while we await PostgreSQL or yield a chunk.
    # Run it once, on the fetched rows, without sending the statement again.
    _orm_transaction.allow_fallback()
    if isinstance(pool, _orm_transaction._TransactionPool):
        raise NotSupportedError("Cannot run a new model hook on a thread inside a loop transaction.")
    return await SyncToAsync(native_rows)(queryset, shape, rows, pool.alias)


async def _native_select(
    queryset: QuerySet, database: _Database, terminal: str, args=(), kwargs=None, *, private=False
) -> Any:
    """Execute a native plan on the same lease, with the same logging and cancellation."""
    pool, wrapper = database
    if pool.pg_version is None:
        await pool.prepare()
    if not _prepare_wrapper(pool, wrapper):
        return _MISSING
    compiled = _orm_native.compile_select(queryset, wrapper, terminal, args, kwargs, private=private)
    if compiled is None:
        return _MISSING
    sql, params, shape = compiled
    if terminal == "count":
        shape = count_state(type(wrapper.ops))
    try:
        rows = await pool.fetch(wrapper, sql, params) if sql else []
    except _OnThread:
        # The pool can decline the parameters only before sending the statement.
        return _MISSING
    if terminal == "count":
        return count_result(shape, rows, wrapper)
    if terminal == "exists":
        return bool(rows)
    if terminal == "aggregate":
        return shape.result(rows[0] if rows else None)
    items = _build_native(queryset, shape, rows, database) if shape is not None else []
    if type(items) is not list:
        items = await items
    if queryset._prefetch_related_lookups:
        await _prefetch(items, queryset._prefetch_related_lookups)
    return items


def _owner_rows(queryset, compiler, alias, version):
    """Evaluate a declined SELECT on its owner, retaining the compiled column layout."""
    db = connections[alias]
    if not _orm_intercept._caller(db) or not _orm_intercept._can_dispatch(db):
        queryset._fetch_all()
        return None
    # A metadata-only expression can inspect the server version without
    # opening a second physical connection. Never replace an existing value.
    if version is not None:
        vars(db).setdefault("pg_version", version)
    original = compiler.connection
    previous_connection = db.connection
    compiler.connection = db
    try:
        # execute_sql() intercepts this compiler just like any other sync
        # read. A custom projection and its nested SQL run on this thread.
        rows = [row for batch in compiler.execute_sql() for row in batch]
        # A prior request can leave an idle autocommit connection on this
        # worker. It does not determine where the current rows are built.
        if db.connection is not previous_connection or _orm_runtime._needs_connection(db) or owner_converters(compiler):
            return _build(queryset, compiler, rows, alias), None
        return None, rows
    finally:
        compiler.connection = original


def _owner_build(queryset, compiler, rows, alias, **options):
    # The query has already run. A converter or model hook that needs a
    # synchronous connection must use the same rows, even under concurrent writes.
    original = compiler.connection
    compiler.connection = connections[alias]
    try:
        return _build(queryset, compiler, rows, alias, **options)
    finally:
        compiler.connection = original


async def _fetch_all(queryset: QuerySet, database: _Database, *, private=False) -> None:
    """Fill the result cache of ``queryset``: ``QuerySet._fetch_all`` with the query on the event loop."""
    pool = database.pool
    alias = pool.alias
    # A custom filter() or order_by() can select another database on the clone.
    # Let Django read that clone on its own connection without running the router again here.
    if queryset._db is not None and queryset._db != alias:
        _orm_transaction.allow_fallback()
        await SyncToAsync(queryset._fetch_all)()
        return
    # A private terminal clone can discard compiler metadata. For public
    # iteration try only reads that can retain it on the original Query.
    if _orm_native.can_iterate(queryset, pool.pg_version is not None):
        items = await _native_select(queryset, database, "all", private=private)
        if items is not _MISSING:
            if queryset._prefetch_related_lookups:
                queryset._prefetch_done = True
            queryset._result_cache = items
            return
    # A router can give another database for each call of ``queryset.db``. The read uses the database of its pool.
    compiler = queryset.query.get_compiler(using=alias)
    rows = await _rows(pool, compiler)
    if rows is None:
        _orm_transaction.allow_fallback()
        if (
            type(compiler) is not _orm_intercept.SQLCompiler
            or compiler.select is not None
            or pool.wrapped
            or not _orm_resolved.enabled()
        ):
            await SyncToAsync(queryset._fetch_all)()
            return
        result = await SyncToAsync(_owner_rows)(queryset, compiler, alias, pool.pg_version)
        if result is None:
            return
        items, rows = result
    if rows is not None:
        try:
            items = _build(queryset, compiler, rows, alias)
        except SynchronousOnlyOperation as error:
            _remember_thread_model(queryset, compiler, error)
            _orm_transaction.allow_fallback()
            items = await SyncToAsync(_owner_build)(queryset, compiler, rows, alias)
    # Another task can finish its prefetch while this query waits.
    # Each new set of rows needs its own related objects.
    if queryset._prefetch_related_lookups:
        await _prefetch(items, queryset._prefetch_related_lookups)
        queryset._prefetch_done = True
    queryset._result_cache = items


async def load(queryset: QuerySet) -> bool:
    """Read the rows of ``queryset`` from the event loop, for a QuerySet that a handler returns.

    Returns False for a read that must use the ORM thread pool (see
    ``_row_database``). The caller then loads the QuerySet there. Call this
    function only when ``enabled`` is true.
    """
    # A QuerySet that has its rows has no query to send. The handler can have changed the rows.
    if queryset._result_cache is not None:
        return (
            standard_queryset(queryset)
            and type(queryset)._fetch_all is _django_fetch_all
            and (not queryset._prefetch_related_lookups or queryset._prefetch_done)
        )
    database = _row_database(queryset)
    if database is None:
        return False
    await _fetch_all(queryset, database)
    return True


def _aiter(self: QuerySet) -> Any:
    """``QuerySet.__aiter__``: the rows of ``async for``."""

    async def generator() -> Any:
        # Another iterator of this QuerySet can have read the rows after this one was made.
        if self._result_cache is None:
            # The code that reads the iterator can be in a transaction that started after this call.
            database = _row_database(self)
            if database is None:
                _orm_transaction.allow_fallback()
                async for item in _django_aiter(self):
                    yield item
                return
            await _fetch_all(self, database)
        elif type(self)._fetch_all is not _django_fetch_all or (
            self._prefetch_related_lookups and not self._prefetch_done
        ):
            # Even a populated cache may require custom work or prefetch.
            _orm_transaction.allow_fallback()
            async for item in _django_aiter(self):
                yield item
            return
        for item in self._result_cache:
            yield item

    return generator()


class _TransactionCursor:
    """Track the lifetime of a transaction iterator, including buffered results."""

    __slots__ = ("name", "tx")
    _ids = itertools.count()

    def __init__(self, pool: _orm_transaction._TransactionPool) -> None:
        self.tx = pool._tx
        self.name = f"_bolt_tx_{next(self._ids)}"

    async def declare(self, sql: str, params: Any) -> None:
        tx = self.tx
        tx._check()
        try:
            await tx._session(f'DECLARE "{self.name}" NO SCROLL CURSOR WITHOUT HOLD FOR {sql}', params)
        except BaseException:
            tx._failed = True
            raise
        tx.orm_pool._cursors.add(self.name)

    def check(self) -> None:
        self.tx._check()
        if self.name not in self.tx.orm_pool._cursors:
            raise TransactionManagementError("The iterator's savepoint was rolled back.")

    async def fetch(self, size: int) -> list[tuple]:
        self.check()
        try:
            return await self.tx._session(f'FETCH FORWARD {size} FROM "{self.name}"', rows=True)
        except BaseException:
            self.tx._failed = True
            raise

    async def close(self, *, buffered: bool) -> None:
        tx = self.tx
        # A finalizer may run in another task or after the lease ended.
        # PostgreSQL closes any remaining portals on COMMIT or ROLLBACK.
        if tx._session is None or tx._failed or tx._owner is not asyncio.current_task():
            return
        if self.name in tx.orm_pool._cursors:
            if not buffered:
                await tx._control(f'CLOSE "{self.name}"')
            tx.orm_pool._cursors.remove(self.name)


async def _aiterator(self: QuerySet, chunk_size: int = 2000) -> Any:
    """``QuerySet.aiterator``: the rows in chunks of ``chunk_size``, and no result cache.

    As Django, the read opens a cursor of the server, and each chunk is one
    ``FETCH`` statement. The cursor closes at the last row, and also when the
    code that reads the iterator stops before that row. With
    ``DISABLE_SERVER_SIDE_CURSORS``, Django reads all rows with one statement,
    and builds them in chunks.
    """
    if chunk_size <= 0:
        raise ValueError("Chunk size must be strictly positive.")
    database = _row_database(self)
    compiler = cursor = rows = tx_cursor = native = None
    if database is not None:
        pool, wrapper = database
        transactional = isinstance(pool, _orm_transaction._TransactionPool)
        alias = pool.alias
        if _orm_native.is_plan(self):
            if pool.pg_version is None:
                await pool.prepare()
            if _prepare_wrapper(pool, wrapper):
                native = _orm_native.compile_select(self, wrapper, "all")
        if native is None:
            compiler = self.query.get_compiler(using=alias)
            statement = await _compiled(pool, compiler)
        else:
            statement = native[:2] if native[0] else ()
        if wrapper.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS"):
            if statement:
                with contextlib.suppress(_OnThread):
                    rows = await pool.fetch(wrapper, *statement)
            else:
                rows = statement
            if transactional and rows:
                # Rollback invalidates these buffered rows just like a portal.
                tx_cursor = _TransactionCursor(pool)
                pool._cursors.add(tx_cursor.name)
        else:
            # Both cursor paths bind the parameters during DECLARE.
            if statement and not can_bind(statement[1], wrapper.Database):
                statement = None
            if statement:
                if transactional:
                    chunk_size = operator.index(chunk_size)
                    tx_cursor = _TransactionCursor(pool)
                    await tx_cursor.declare(*statement)
                else:
                    with contextlib.suppress(_OnThread):
                        cursor = await pool.declare(wrapper, *statement)
            elif statement is not None:
                rows = ()
    if rows is not None and not rows:
        # An empty predicate can finish before the compiler selects columns.
        return
    if cursor is None and tx_cursor is None and rows is None:
        _orm_transaction.allow_fallback()
        async for item in _django_aiterator(self, chunk_size):
            yield item
            _orm_transaction.allow_fallback()
        return

    loop = asyncio.get_running_loop()
    options = {"chunked_fetch": rows is None, "chunk_size": chunk_size}
    # ``execute_sql`` removes the columns that the query selects only to order the rows.
    columns = compiler.col_count if compiler is not None and compiler.has_extra_select else None
    on_thread = False
    start = 0
    try:
        while True:
            if rows is not None:
                chunk = rows[start : start + chunk_size]
                start += chunk_size
            elif tx_cursor is not None:
                chunk = await tx_cursor.fetch(chunk_size)
            else:
                chunk = await pool.fetch_cursor(*cursor, chunk_size)
            if columns is not None:
                chunk = [row[:columns] for row in chunk]
            if native is not None:
                items = _build_native(self, native[2], chunk, database)
                if type(items) is not list:
                    items = await items
            elif not on_thread:
                try:
                    items = _build(self, compiler, chunk, alias, **options)
                except SynchronousOnlyOperation as error:
                    # The code that builds a row queried: see ``_fetch_all``. A thread builds
                    # this chunk again, and each later chunk.
                    _remember_thread_model(self, compiler, error)
                    on_thread = True
            if on_thread:
                _orm_transaction.allow_fallback()
                items = await SyncToAsync(_owner_build)(self, compiler, chunk, alias, **options)
            if self._prefetch_related_lookups:
                await _prefetch(items, self._prefetch_related_lookups, cursor_open=cursor is not None)
            for item in items:
                yield item
                # On every resumption, validate the scope before yielding
                # another buffered row, building a chunk or prefetching.
                if tx_cursor is not None:
                    tx_cursor.check()
                elif _orm_transaction.active_atomic() is not None:
                    raise TransactionManagementError("Cannot fetch an outside cursor inside an atomic block.")
            if len(chunk) < chunk_size:
                return
    finally:
        if tx_cursor is not None:
            await tx_cursor.close(buffered=rows is not None)
        if cursor is not None:
            # The garbage collector can end this generator on another thread. Only the thread of the loop uses a pool.
            if asyncio._get_running_loop() is loop:
                pool.close_cursor(*cursor)
            else:
                loop.call_soon_threadsafe(pool.close_cursor, *cursor)


def _route_on_clone(queryset: QuerySet) -> bool:
    """Django routes a single-row read when the private, limited query is ready.

    A router can change the parent QuerySet or install a hook. A clone owns
    its WHERE node but can still share individual lookups with its parent.
    """
    return not queryset._db and has_routers() and _loop_for_reads() is not None


async def _aget(self: QuerySet, *args: Any, **kwargs: Any) -> Any:
    """``QuerySet.aget``. The lines after the pool are those of ``QuerySet.get``, with the fetch awaited."""
    planned = _orm_native.is_plan(self)
    if type(self).get is not _django_get or ((args or kwargs) and (self._query if planned else self.query).combinator):
        return await _orm_transaction.fallback(_django_aget, self, *args, **kwargs)
    if _route_on_clone(self):
        database = None
    else:
        database = _row_database(self)
        if database is None:
            return await _orm_transaction.fallback(_django_aget, self, *args, **kwargs)
        if _orm_native.can_derive(self, database.pool.pg_version is not None, "get"):
            items = await _native_select(self, database, "get", args, kwargs)
            if items is not _MISSING:
                return _one(self.model, items)
    try:
        clone = self._chain() if self.query.combinator else filter_for_read(self, *args, **kwargs)
        if self.query.can_filter() and not self.query.distinct_fields:
            # A fresh Django clone is already private to this get(). Clear
            # its ordering in place instead of cloning the query again.
            if (
                standard_queryset(self)
                and type(clone).order_by in (_django_order_by, _orm_native.order_rows)
                and clone is not self
                and can_fold_clone(clone)
            ):
                clone.query.clear_ordering(force=True)
            else:
                clone = clone.order_by()
    except SynchronousOnlyOperation:
        # A method of the class queried, for example its own ``order_by``. Only a thread can run it.
        return await _orm_transaction.fallback(_django_aget, self, *args, **kwargs)
    # PostgreSQL takes a limit with ``select_for_update``, so ``get`` always sets the limit here.
    limit = MAX_GET_RESULTS
    clone.query.set_limits(high=limit)
    if database is None:
        database = _row_database(clone)
        if database is None:
            return await _orm_transaction.fallback(_django_aget, self, *args, **kwargs)
    await _fetch_all(clone, database, private=type(self) is QuerySet and clone is not self)
    return _one(self.model, clone._result_cache)


def _one(model: type, items: list[Any]) -> Any:
    """Apply Django's get() cardinality and exception messages to both compilers."""
    limit = MAX_GET_RESULTS
    num = len(items)
    if num == 1:
        return items[0]
    if not num:
        raise model.DoesNotExist(f"{model._meta.object_name} matching query does not exist.")
    raise model.MultipleObjectsReturned(
        "get() returned more than one {} -- it returned {}!".format(
            model._meta.object_name,
            num if num < limit else f"more than {limit - 1}",
        )
    )


class _Unfetched(Exception):  # noqa: N818 - not an error: it carries a QuerySet out of a sync method
    """A sync ``QuerySet`` method reached the point where it reads its rows."""

    def __init__(self, queryset: QuerySet) -> None:
        # The QuerySet is not an argument of the exception: the text of an exception shows its arguments.
        super().__init__()
        self.queryset = queryset


# QuerySet class -> its subclass that raises ``_Unfetched`` where it would query.
_stopping_classes: dict[type, type] = {}


def _stopping_class(queryset_class: type) -> type:
    stopping = _stopping_classes.get(queryset_class)
    if stopping is None:

        def _fetch_all(self: QuerySet) -> None:
            raise _Unfetched(self)

        stopping = _stopping_classes[queryset_class] = type(
            queryset_class.__name__, (queryset_class,), {"_fetch_all": _fetch_all, "__module__": __name__}
        )
    return stopping


async def _first_row(queryset: QuerySet, method: str, django_method: Any, fields: tuple[Any, ...] | None = None) -> Any:
    """Run first/last or earliest/latest with Django's ordering and limits.

    For standard queries a single private clone suffices. For custom
    QuerySets and version-dependent ordering, call Django on a clone that
    stops where it would query. If a method of the class itself needs the
    database, run the full operation on a thread.
    """
    if _route_on_clone(queryset):
        database = None
    else:
        database = _row_database(queryset)
        if database is None:
            return await _orm_transaction.fallback(django_method, queryset, *(fields or ()))
        if _orm_native.can_derive(queryset, database.pool.pg_version is not None, method):
            items = await _native_select(queryset, database, method, fields or ())
            if items is not _MISSING:
                if fields is not None:
                    return _one(queryset.model, items)
                return items[0] if items else None
    try:
        built = one_row(queryset, method, fields)
        private = type(queryset) is QuerySet and built is not None and built is not queryset
        if built is None:
            if type(queryset) is QuerySet:
                # Django creates its own clones. An extra clone can change a custom predicate.
                clone = object.__new__(_stopping_class(QuerySet))
                vars(clone).update(vars(queryset))
            else:
                clone = queryset._chain()
                clone.__class__ = _stopping_class(type(queryset))
            return getattr(clone, method)(*(fields or ()))
    except _Unfetched as unfetched:
        private = False
        built = unfetched.queryset
        built.__class__ = type(queryset)
    except SynchronousOnlyOperation:
        return await _orm_transaction.fallback(django_method, queryset, *(fields or ()))
    if database is None:
        database = _row_database(built)
        if database is None:
            return await _orm_transaction.fallback(django_method, queryset, *(fields or ()))
    await _fetch_all(built, database, private=private)
    # ``for obj in queryset[:1]: return obj``
    for row in built._result_cache:
        return row
    if fields is not None:
        # earliest/latest finish with get(), even when a projected row is None.
        raise queryset.model.DoesNotExist(f"{queryset.model._meta.object_name} matching query does not exist.")
    return None


async def _aearliest(self: QuerySet, *fields: Any) -> Any:
    if (
        type(self).earliest is not _django_earliest
        or type(self).get is not _django_get
        or type(self)._earliest is not _django_get_earliest
    ):
        return await _orm_transaction.fallback(_django_aearliest, self, *fields)
    return await _first_row(self, "earliest", _django_aearliest, fields)


async def _alatest(self: QuerySet, *fields: Any) -> Any:
    if (
        type(self).latest is not _django_latest
        or type(self).get is not _django_get
        or type(self)._earliest is not _django_get_earliest
    ):
        return await _orm_transaction.fallback(_django_alatest, self, *fields)
    return await _first_row(self, "latest", _django_alatest, fields)


async def _afirst(self: QuerySet) -> Any:
    """``QuerySet.afirst``."""
    if self._result_cache is not None:
        # An unordered first() may need a new query ordered by primary key.
        if not standard_queryset(self) or type(self).first is not _django_first:
            return await _orm_transaction.fallback(_django_afirst, self)
        state = _orm_native.pending(self)
        if state is not None:
            ordered = state.plan.first_from_cache
        else:
            ordered = self.ordered or (django.VERSION >= (6, 1) and not self.query.default_ordering)
        if ordered:
            return self._result_cache[0] if self._result_cache else None
    if type(self).first is not _django_first:
        return await _orm_transaction.fallback(_django_afirst, self)
    return await _first_row(self, "first", _django_afirst)


async def _alast(self: QuerySet) -> Any:
    """``QuerySet.alast``."""
    if type(self).last is not _django_last:
        return await _orm_transaction.fallback(_django_alast, self)
    return await _first_row(self, "last", _django_alast)


async def _aexists(self: QuerySet) -> bool:
    """``QuerySet.aexists``: the lines of ``QuerySet.exists`` and ``Query.has_results``, with the query awaited."""
    if type(self).exists is not _django_exists:
        return await _orm_transaction.fallback(_django_aexists, self)
    if self._result_cache is not None:
        return bool(self._result_cache)
    # exists() doesn't instantiate models or perform prefetches.
    database = _query_database(self)
    if database is None:
        return await _orm_transaction.fallback(_django_aexists, self)
    result = await _scalar(self, database, exists=True)
    if result is _MISSING:
        query = _orm_scalar.exists_query(self.query) or self.query.exists()
        rows = await _rows(database.pool, query.get_compiler(using=database.pool.alias))
        result = bool(rows) if rows is not None else None
    if result is None:
        return await _orm_transaction.fallback(_django_aexists, self)
    return result


async def _acontains(self: QuerySet, obj: Any) -> bool:
    """Use the same primary-key existence check as QuerySet.contains()."""
    if (
        type(self).contains is not _django_contains
        or type(self).exists is not _django_exists
        or type(self).filter is not _django_filter
        or _loop_for_reads() is None
    ):
        return await _orm_transaction.fallback(_django_acontains, self, obj)
    try:
        if self._fields is not None or self._result_cache is not None:
            return _django_contains(self, obj)
        if (self._query if _orm_native.is_plan(self) else self.query).combinator:
            return _django_contains(self, obj)
        if obj._meta.concrete_model != self.model._meta.concrete_model or not obj._is_pk_set():
            return _django_contains(self, obj)
        filtered = self.filter(pk=obj.pk) if _orm_native.is_plan(self) else filter_for_read(self, pk=obj.pk)
    except (AttributeError, SynchronousOnlyOperation):
        return await _orm_transaction.fallback(_django_acontains, self, obj)
    return await _aexists(filtered)


def _bulk_projection(queryset: QuerySet, key: str) -> tuple[QuerySet, Any]:
    """Django 6.1+ adds a missing key to the SELECT, preserving the requested output shape."""
    if (state := _orm_native.pending(queryset)) is not None:
        selected = values = queryset._fields or state.schema.names
    else:
        query = queryset.query
        values = query.values_select
        selected = tuple(query.selected or (*query.extra_select, *values, *query.annotation_select))
    iterable = queryset._iterable_class
    if iterable is ValuesIterable:
        if key in values:
            return queryset, lambda rows: {row[key]: row for row in rows}
        # These dictionaries are private to the new queryset.
        return queryset.values(key, *selected), lambda rows: {row.pop(key): row for row in rows}
    if iterable is FlatValuesListIterable:
        if values == (key,):
            return queryset, lambda rows: {row: row for row in rows}
        return queryset.values_list(key, *selected), lambda rows: {row[0]: row[1] for row in rows}
    if key in selected:
        index = selected.index(key)
        return queryset, lambda rows: {row[index]: row for row in rows}
    if iterable is NamedValuesListIterable:
        # Django includes the added key in named tuples.
        return queryset.values_list(key, *selected, named=True), lambda rows: {row[0]: row for row in rows}
    return queryset.values_list(key, *selected), lambda rows: {row[0]: row[1:] for row in rows}


def _bulk_key_loaded(queryset: QuerySet, key: str) -> bool:
    opts = queryset.model._meta
    if key == "pk" or key == opts.pk.attname:
        return True
    try:
        field = opts.get_field(key)
    except FieldDoesNotExist:
        return False
    if not field.concrete or field.is_relation:
        return False
    if not field.unique and not any(constraint.fields == (key,) for constraint in opts.total_unique_constraints):
        state = _orm_native.pending(queryset)
        source = state.plan if state is not None else queryset.query
        if source.distinct_fields != (key,):
            return False
    if _orm_native.is_plan(queryset):
        return True
    names, deferred = queryset.query.deferred_loading
    return not names or (key in names) != deferred


async def _ain_bulk(self: QuerySet, id_list: Any = None, *, field_name: str = "pk") -> dict[Any, Any]:
    """Fetch Django's batches in order without materializing a second copy of all the rows."""
    if (
        type(self).in_bulk is not _django_in_bulk
        or type(self).__iter__ is not _django_iter
        or type(self).filter is not _django_filter
        or (id_list is not None and type(id_list) not in (list, tuple, set, frozenset, range, dict))
    ):
        return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)
    state = _orm_native.pending(self)
    sliced = state.plan.is_sliced if state is not None else self.query.is_sliced
    if sliced or (id_list is not None and not id_list):
        # Django handles both cases without SQL. It changed the order of validation in 6.1.
        if type(field_name) is str and standard_queryset(self):
            return _django_in_bulk(self, id_list, field_name=field_name)
        return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)
    database = _row_database(self)
    if database is None or not _bulk_key_loaded(self, field_name):
        return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)
    projected = self._iterable_class is not ModelIterable
    if projected and (
        django.VERSION < (6, 1)
        or not standard_queryset(self)
        or self._iterable_class
        not in (ValuesIterable, ValuesListIterable, NamedValuesListIterable, FlatValuesListIterable)
    ):
        return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)

    def index(rows: list) -> dict:
        return {getattr(obj, field_name): obj for obj in rows}

    try:
        base, collect = _bulk_projection(self, field_name) if projected else (self, index)
        if id_list is None:
            batches = (None,)
        else:
            ids = tuple(id_list)
            opts = self.model._meta
            db = database.wrapper
            if django.VERSION < (6, 0):
                width = len(opts.pk_fields) if field_name == "pk" else 1
                size = (db.features.max_query_params or 0) // width
            else:
                size = db.ops.bulk_batch_size([opts.pk], ids)
            batches = (ids[i : i + size] for i in range(0, len(ids), size)) if size and size < len(ids) else (ids,)
    except SynchronousOnlyOperation:
        return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)

    result = None
    for batch in batches:
        try:
            qs = base._chain() if batch is None else base.filter(**{f"{field_name}__in": batch})
        except SynchronousOnlyOperation:
            if result is None:
                return await _orm_transaction.fallback(_django_ain_bulk, self, id_list, field_name=field_name)
            # Don't replay any reads already completed.
            _orm_transaction.allow_fallback()
            qs = await SyncToAsync(base.filter)(**{f"{field_name}__in": batch})
        await _fetch_all(qs, database, private=type(base) is QuerySet and qs is not base)
        try:
            items = collect(qs._result_cache)
        except SynchronousOnlyOperation:
            _orm_transaction.allow_fallback()
            items = await SyncToAsync(collect)(qs._result_cache)
        if result is None:
            result = items
        else:
            result.update(items)
    return result or {}


class _Reached(Exception):  # noqa: N818 - not an error: it carries a compiler out of a sync method
    """Sync ORM code reached the point where it sends a statement."""

    def __init__(self, compiler: Any, result_type: Any) -> None:
        super().__init__()
        self.compiler = compiler
        self.result_type = result_type


# Compiler class of Django -> its subclass that stops where it would send a statement.
_stopping_compilers: dict[type, type] = {}


def _stop(self: Any, result_type: Any = None, *args: Any, **kwargs: Any) -> Any:
    """``SQLCompiler.execute_sql`` of a stopping compiler."""
    # Restore the real PostgreSQL compiler before handing the resolved
    # query to the renderer. The temporary class only traps execute_sql().
    base = type(self).__base__
    if base in _orm_resolved.READ_COMPILERS and _stopping_compilers.get(base) is type(self) and _orm_resolved.enabled():
        self = base(self.query, self.connection, self.using, elide_empty=self.elide_empty)
    raise _Reached(self, result_type)


def _to_the_statement(queryset: QuerySet, alias: str, ops: Any, method: Any, args: Any, kwargs: Any) -> Any:
    """Call ``method(queryset, ...)`` of Django. Raise ``_Reached`` where Django would send a statement.

    ``ops`` is of the connection wrapper of this request, and this function
    does not wait. Thus no other read gets a stopping compiler.
    """
    make = type(ops).compiler

    def compiler(name: str) -> type:
        real = make(ops, name)
        stopping = _stopping_compilers.get(real)
        if stopping is None:
            stopping = _stopping_compilers[real] = type(
                real.__name__, (real,), {"execute_sql": _stop, "__module__": __name__}
            )
        return stopping

    # A router can give another database for each call of ``queryset.db``. The read uses the database of its pool.
    database_of_the_queryset = queryset._db
    queryset._db = alias
    ops.compiler = compiler
    try:
        return method(queryset, *args, **kwargs)
    finally:
        del ops.compiler
        queryset._db = database_of_the_queryset


def _convert_aggregate(compiler: Any, row: Any, cols: Any) -> Any:
    converted = compiler.apply_converters((row,), compiler.get_converters(cols))
    if compiler.has_composite_fields(cols):
        converted = compiler.composite_fields_to_tuples(converted, cols)
    return next(converted)


def _convert_aggregate_on_thread(query: Any, alias: str, row: Any, cols: Any) -> Any:
    # Converters receive the connection of the compiler. Get this thread's wrapper.
    return _convert_aggregate(query.get_compiler(using=alias), row, cols)


async def _scalar(queryset: QuerySet, database: _Database, *, exists: bool) -> Any:
    """Return a simple count or existence result, _MISSING for full compilation, or None for a thread."""
    terminal = "exists" if exists else "count"
    if _orm_native.can_derive(queryset, database.pool.pg_version is not None, terminal):
        result = await _native_select(queryset, database, terminal)
        if result is not _MISSING:
            return result
    if not exists and not standard_aggregation():
        return None
    # A declined compiler repeats the public count() or exists() on its owner.
    # Hand off before Django invokes an application predicate's clone().
    if not isinstance(database.pool, _orm_transaction._TransactionPool) and not can_fold_clone(queryset):
        return None
    if _orm_resolved.enabled() or (database.pool.pg_version is None and has_empty_predicate(queryset)):
        # For an existing Query let exists()/get_aggregation() resolve
        # it and compile the complete statement in _compiled(). Splitting
        # out WHERE for the legacy cache would compile the predicate twice.
        return _MISSING
    pool, wrapper = database
    alias = pool.alias
    if not await _prepare(pool, wrapper):
        return None

    def build() -> Any:
        if exists:
            return queryset.query.exists().get_compiler(using=alias)
        try:
            _to_the_statement(queryset, alias, wrapper.ops, _django_count, (), {})
        except _Reached as reached:
            if reached.result_type == SINGLE:
                return reached.compiler
        raise _OnThread

    try:
        compiler = queryset.query.get_compiler(using=alias)
        statement = pool.select_cache.scalar(compiler, exists=exists, build=build)
        if statement is None:
            return _MISSING
        sql, params, expression = statement
    except EmptyResultSet:
        return False if exists else 0
    except (SynchronousOnlyOperation, _OnThread):
        return None
    try:
        rows = await pool.fetch(wrapper, sql, params)
    except _OnThread:
        return None
    if exists:
        return bool(rows)
    converters = compiler.get_converters((expression,))
    return next(compiler.apply_converters(rows, converters))[0]


async def _aggregation(
    queryset: QuerySet, database: _Database, method: Any, args: Any, kwargs: Any, key: str | None
) -> Any:
    """Run ``count`` or ``aggregate`` of Django, with the statement on the event loop.

    ``key`` is the entry of the aggregation that the method returns, or None
    for the whole aggregation. Returns ``_MISSING`` when a thread must run
    the method.

    Django builds an aggregate query in more than one way, and that code
    differs between versions. So this function does not copy it. It runs the
    method of Django to the point where Django would send the statement.
    That gives the compiler. The event loop reads the row. The last lines
    are those of ``Query.get_aggregation`` after the statement, which are the
    same in each supported version of Django.
    """
    pool, wrapper = database
    alias = pool.alias
    defer = pool.pg_version is None and has_empty_predicate(queryset)
    if not defer and not await _prepare(pool, wrapper):
        return _MISSING
    # A custom outer compiler can change the inner query. Delegate before
    # _to_the_statement() can run the hook and a fallback can repeat it.
    if not standard_aggregation():
        return _MISSING

    def build() -> Any:
        try:
            _to_the_statement(queryset, alias, wrapper.ops, method, args, kwargs)
        except _Reached as reached:
            if reached.result_type == SINGLE:
                return reached.compiler
        raise _OnThread

    statement = None
    try:
        if (
            method is _django_aggregate
            and not defer
            and standard_queryset(queryset)
            and (args or kwargs)
            and not _orm_resolved.enabled()
        ):
            from ._orm_aggregates import compile_summary  # noqa: PLC0415

            compiler = queryset.query.get_compiler(using=alias)
            statement = compile_summary(pool.select_cache, compiler, args, kwargs, build)
        if statement is None:
            # A call that needs no statement, such as aggregate(), returns directly.
            return _to_the_statement(queryset, alias, wrapper.ops, method, args, kwargs)
    except _Reached as reached:
        if reached.result_type != SINGLE:
            return _MISSING
        compiler = reached.compiler
    except (SynchronousOnlyOperation, _OnThread):
        return _MISSING
    if statement is None:
        rows = await _all_columns(pool, compiler)
        if rows is None:
            return _MISSING
        annotations = compiler.query.annotation_select
    else:
        sql, params, annotations = statement
        try:
            rows = await pool.fetch(wrapper, sql, params)
        except _OnThread:
            return _MISSING
        compiler.col_count = len(annotations)
    if rows:
        # ``execute_sql`` gives the first row, with the columns that the query asked for.
        row = rows[0][: compiler.col_count]
        # A cached statement keeps its annotations separately from the query.
        cols = annotations.values()
        try:
            result = _convert_aggregate(compiler, row, cols)
        except SynchronousOnlyOperation:
            # The SQL has already run and can have effects, for example nextval().
            _orm_transaction.allow_fallback()
            result = await SyncToAsync(_convert_aggregate_on_thread)(compiler.query, alias, row, cols)
    else:
        # Django sends no statement for a query that can match nothing.
        result = [expression.empty_result_set_value for expression in annotations.values()]
    aggregation = dict(zip(annotations, result, strict=False))
    return aggregation if key is None else aggregation[key]


async def count(queryset: QuerySet) -> int | None:
    """Count the rows of ``queryset`` from the event loop: ``QuerySet.count``.

    Returns None for a read that must use the ORM thread pool (see
    ``_database_on``), and for a QuerySet class with its own ``count``. Call this
    function only when ``enabled`` is true.
    """
    if type(queryset).count is not _django_count:
        return None
    if queryset._result_cache is not None:
        # Django counts the rows that the QuerySet has, and uses no connection.
        return len(queryset._result_cache)
    database = _query_database(queryset)
    if database is None:
        return None
    result = await _scalar(queryset, database, exists=False)
    if result is not _MISSING:
        return result
    if (
        _orm_resolved.enabled()
        and standard_queryset(queryset)
        and (query := _orm_scalar.count_query(queryset.query)) is not None
    ):
        pool, wrapper = database
        # An empty predicate gives (). None sends the original count() to a thread.
        rows = await _all_columns(pool, query.get_compiler(using=pool.alias))
        return None if rows is None else count_result(count_state(type(wrapper.ops)), rows, wrapper)
    # ``Query.get_count`` gives this entry of its aggregation.
    result = await _aggregation(queryset, database, _django_count, (), {}, "__count")
    return None if result is _MISSING else result


async def _acount(self: QuerySet) -> int:
    """``QuerySet.acount``."""
    result = await count(self)
    if result is None:
        return await _orm_transaction.fallback(_django_acount, self)
    return result


async def _aaggregate(self: QuerySet, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """``QuerySet.aaggregate``."""
    database = _query_database(self) if type(self).aggregate is _django_aggregate else None
    if database is None:
        return await _orm_transaction.fallback(_django_aaggregate, self, *args, **kwargs)
    if _orm_native.can_derive(self, database.pool.pg_version is not None, "aggregate"):
        result = await _native_select(self, database, "aggregate", args, kwargs)
        if result is not _MISSING:
            return result
    if not isinstance(database.pool, _orm_transaction._TransactionPool) and not can_fold_clone(self):
        return await _orm_transaction.fallback(_django_aaggregate, self, *args, **kwargs)
    result = await _aggregation(self, database, _django_aggregate, args, kwargs, None)
    if result is _MISSING:
        return await _orm_transaction.fallback(_django_aaggregate, self, *args, **kwargs)
    return result


def configure() -> None:
    """Read the setting and the limits of the pools. The server calls this function at startup.

    With the setting on, Bolt installs compiler interception and direct QuerySet adapters.
    With the setting off, it gets Django's methods back in their place.

    Raises:
        ImproperlyConfigured: BOLT_ASYNC_ORM_ON_LOOP or BOLT_ASYNC_ORM_NATIVE is not a bool, or
            DJANGO_BOLT_LOOP_CONNECTIONS or DJANGO_BOLT_LOOP_PIPELINE_DEPTH
            is not an int of 1 or more.
    """
    global enabled, _connection_limit, _pipeline_depth
    global _query_span
    limit = _thread_count(CONNECTIONS_VARIABLE)
    depth = _thread_count(PIPELINE_VARIABLE)
    if not settings.configured:
        return
    if type(getattr(settings, "BOLT_ORM_POOL_STATS", False)) is not bool:
        raise ImproperlyConfigured("BOLT_ORM_POOL_STATS must be a bool.")
    _connection_limit = limit or DEFAULT_CONNECTIONS
    _pipeline_depth = depth or DEFAULT_PIPELINE_DEPTH
    _query_span = _sentry_span if _sentry_is_on() else None
    # The code of a model can change between two servers of one process, as in tests.
    _models_on_threads.clear()
    setting = getattr(settings, SETTING, _orm_runtime.installed)
    if type(setting) is not bool:
        raise ImproperlyConfigured(f"{SETTING} must be a bool, got {type(setting).__name__} {setting!r}.")
    _orm_writes.configure(setting, supported=sys.platform != "win32")
    if setting and sys.platform == "win32":
        # The event loop of a worker watches sockets only on Unix.
        logger.warning("%s has no effect on Windows. The async ORM uses the ORM thread pool.", SETTING)
        setting = False
    _orm_native.configure(setting)
    enabled = setting
    for name, method, django_method in (
        ("__aiter__", _aiter, _django_aiter),
        ("aiterator", _aiterator, _django_aiterator),
        ("aget", _aget, _django_aget),
        ("afirst", _afirst, _django_afirst),
        ("alast", _alast, _django_alast),
        ("aearliest", _aearliest, _django_aearliest),
        ("alatest", _alatest, _django_alatest),
        ("acontains", _acontains, _django_acontains),
        ("ain_bulk", _ain_bulk, _django_ain_bulk),
        ("aexists", _aexists, _django_aexists),
        ("acount", _acount, _django_acount),
        ("aaggregate", _aaggregate, _django_aaggregate),
    ):
        configure_method(QuerySet, name, django_method, method, enabled=enabled)
    writes = getattr(settings, _orm_writes.SETTING, False)
    _orm_runtime.configure_transactions(enabled and writes)
    _orm_intercept.configure(enabled, writes=writes)
    if _orm_native.enabled or _orm_native.resolved_only:
        _orm_watch.enable()


def close_connections() -> None:
    """Close the loop connections of the process. Call it when no request runs.

    The test client calls this function when it closes. An open connection
    blocks the drop of the test database.
    """
    with _loops_lock:
        loops = list(_loops)
        _loops.clear()
    for loop in loops:
        pools = loop._query_pools
        for pool in pools.values():
            if pool is not None:
                pool.close()
        pools.clear()
