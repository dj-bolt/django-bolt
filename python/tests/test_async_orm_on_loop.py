"""``BOLT_ASYNC_ORM_ON_LOOP`` with a database that the event loop cannot query.

The loop connections are PostgreSQL connections. A read from another database
must use the ORM thread pool, as with the setting off.
``integration/test_async_orm_on_loop_postgres.py`` has the PostgreSQL tests.
"""

from __future__ import annotations

import asyncio
import contextvars
import ctypes
import sys
import threading
from types import MappingProxyType, SimpleNamespace
from typing import Any

import psycopg
import pytest
from asgiref import local
from asgiref.sync import AsyncToSync, async_to_sync
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, models
from django.db.backends.sqlite3.base import SQLiteCursorWrapper
from django.db.models import QuerySet
from django.test import override_settings

from django_bolt import BoltAPI, async_orm, concurrency
from django_bolt.db import fetch_all
from django_bolt.testing import TestClient


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("enabled", [False, True])
def test_sql_read_api_binds_values_and_returns_empty_rows(enabled):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        value = "a'b %s"
        return [await fetch_all("SELECT %s", [value]), await fetch_all("SELECT 1 WHERE 1=0")]

    try:
        with override_settings(BOLT_ASYNC_ORM_ON_LOOP=enabled), TestClient(api) as client:
            assert client.get("/read").json() == [[["a'b %s"]], []]
    finally:
        concurrency.check_pool_environment()


@pytest.mark.django_db
def test_sql_read_api_accepts_a_read_only_mapping():
    params = MappingProxyType({"value": 42})
    assert async_to_sync(fetch_all)("SELECT %(value)s", params) == [(42,)]


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["empty", "positional", "mapping"])
def test_sql_read_api_normalizes_driver_results(monkeypatch, kind):
    # Use SQLite with a buffered cursor that returns a tuple, as mysqlclient does.
    fetch = SQLiteCursorWrapper.fetchall

    def buffered(cursor):
        rows = fetch(cursor)
        if kind == "mapping":
            return tuple({"b": b, "a": a} for a, b in rows)
        return tuple(list(row) for row in rows)

    monkeypatch.setattr(SQLiteCursorWrapper, "fetchall", buffered)
    rows = async_to_sync(fetch_all)("SELECT 1 AS a, 2 AS b WHERE %s", [kind != "empty"])
    assert rows == ([] if kind == "empty" else [(1, 2)])


class SqliteThreadNameField(models.CharField):
    """A field that reads as the name of the thread that built its row."""

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> str:
        return threading.current_thread().name


class SqliteLoopProbe(models.Model):
    label = models.CharField(max_length=50)
    built_on = SqliteThreadNameField(max_length=50, default="")

    class Meta:
        app_label = "django_bolt"


@pytest.fixture
def probe_table():
    table_name = SqliteLoopProbe._meta.db_table
    with connection.schema_editor() as schema_editor:
        if table_name not in connection.introspection.table_names():
            schema_editor.create_model(SqliteLoopProbe)
    SqliteLoopProbe.objects.create(label="a")
    try:
        yield
    finally:
        SqliteLoopProbe.objects.all().delete()
        with connection.schema_editor() as schema_editor:
            if table_name in connection.introspection.table_names():
                schema_editor.delete_model(SqliteLoopProbe)


@pytest.fixture
def on_loop():
    """Turn the setting on for the servers of the test."""
    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True):
        yield
    # A server that starts with the setting off gives Django its own methods back.
    concurrency.check_pool_environment()


def _api() -> BoltAPI:
    api = BoltAPI()

    @api.get("/threads")
    async def threads():
        return {
            "async_for": [probe.built_on async for probe in SqliteLoopProbe.objects.all()],
            "aget": (await SqliteLoopProbe.objects.aget(label="a")).built_on,
        }

    return api


def test_empty_context_avoids_the_shared_executor_lock_but_keeps_live_executors(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/affinity")
    async def affinity():
        executors = AsyncToSync.executors
        context = contextvars.Context()
        lookups = []

        def trace(frame, event, arg):
            if event == "call" and frame.f_code.co_name == "__getattr__" and frame.f_locals.get("self") is executors:
                lookups.append(frame.f_locals.get("key"))

        previous = sys.getprofile()
        sys.setprofile(trace)
        try:
            assert context.run(async_orm.can_run_on_loop)
        finally:
            sys.setprofile(previous)
        if type(executors) is getattr(local, "_DefaultLocal", None):
            assert "current" not in lookups
        context.run(setattr, executors, "current", object())
        assert not context.run(async_orm.can_run_on_loop)
        assert contextvars.Context().run(async_orm.can_run_on_loop)
        context.run(delattr, executors, "current")
        assert context.run(async_orm.can_run_on_loop)
        with monkeypatch.context() as patch:
            patch.setattr(AsyncToSync, "executors", SimpleNamespace(current=object()))
            assert not contextvars.Context().run(async_orm.can_run_on_loop)
        with monkeypatch.context() as patch:
            patch.setattr(type(executors), "current", property(lambda obj: obj), raising=False)
            assert not contextvars.Context().run(async_orm.can_run_on_loop)
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/affinity")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}


@pytest.mark.django_db(transaction=True)
def test_a_sqlite_read_uses_the_orm_pool(on_loop, probe_table):
    with TestClient(_api()) as client:
        response = client.get("/threads")

    assert response.status_code == 200, response.text
    threads = response.json()
    # The two reads are two calls to the pool. A pool with more than one thread can give each call its own thread.
    assert threads["aget"].startswith("bolt_orm"), threads
    assert len(threads["async_for"]) == 1, threads
    assert threads["async_for"][0].startswith("bolt_orm"), threads


def test_bolt_orm_pool_stats_requires_a_bool():
    with (
        override_settings(BOLT_ORM_POOL_STATS="false"),
        pytest.raises(ImproperlyConfigured, match="BOLT_ORM_POOL_STATS must be a bool"),
    ):
        TestClient(_api())
    concurrency.check_pool_environment()


@pytest.mark.parametrize("value", ["0", "many"])
@pytest.mark.parametrize("name", ["DJANGO_BOLT_LOOP_CONNECTIONS", "DJANGO_BOLT_LOOP_PIPELINE_DEPTH"])
def test_an_invalid_count_stops_the_server_at_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ImproperlyConfigured, match=f"{name} must be an int of 1 or more"):
        TestClient(_api())


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_a_setting_that_is_not_a_bool_stops_the_server_at_startup(value):
    with (
        override_settings(BOLT_ASYNC_ORM_ON_LOOP=value),
        pytest.raises(ImproperlyConfigured, match="BOLT_ASYNC_ORM_ON_LOOP must be a bool, got "),
    ):
        TestClient(_api())
    # The next server starts with the setting off.
    concurrency.check_pool_environment()


def test_a_server_with_the_setting_off_keeps_the_queryset_method_of_another_library(monkeypatch):
    async def aget_of_a_library(self: Any, *args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(QuerySet, "aget", aget_of_a_library)
    with TestClient(_api()):
        kept = QuerySet.__dict__["aget"]

    assert kept is aget_of_a_library


def test_deliver_finishes_pool_slot_when_waiter_is_cancelled_before_abandon():
    """A result arriving on the same tick as task.cancel() must not raise InvalidStateError or leak in_flight."""
    finished_calls: list[tuple[Any, int, float | None]] = []

    class FakePool:
        def finished(self, link: Any, kind: int = 0, service: float | None = None) -> None:
            link.in_flight -= 1
            finished_calls.append((link, kind, service))

    async def run() -> None:
        loop = asyncio.get_running_loop()
        link = SimpleNamespace(pool=FakePool(), in_flight=1, abandoned=0)
        stmt = async_orm._Statement(link)
        stmt.waiter = loop.create_future()
        stmt.pending = True
        # Simulates task.cancel() cancelling the waiter before except CancelledError sets abandoned=True.
        stmt.waiter.cancel()
        assert stmt.abandoned is False

        async_orm._deliver(stmt, (async_orm._Libpq.ROWS, (), []), 0.002)

        assert stmt.pending is False
        assert link.in_flight == 0
        assert len(finished_calls) == 1

    asyncio.run(run())


def test_close_cursor_releases_both_slots_when_execute_raises():
    """If CLOSE fails with an unexpected error, both the cursor slot and the CLOSE slot are released."""
    finished_calls: list[Any] = []

    class FakeLink:
        closed = False
        in_flight = 1
        encoding = "utf-8"
        binding = None

        def merge(self, sql: Any, params: Any) -> str:
            raise RuntimeError("mogrify failed")

        class native:
            @staticmethod
            def exclusive(fn: Any, *args: Any) -> Any:
                return fn(*args)

    class SubPool(async_orm._Pool):
        def finished(self, link: Any, kind: int = 0, service: float | None = None) -> None:
            link.in_flight -= 1
            finished_calls.append(link)

    pool = object.__new__(SubPool)
    link = FakeLink()
    pool.close_cursor(link, "_bolt_curs_1")
    assert link.in_flight == 0
    assert len(finished_calls) == 2


@pytest.mark.parametrize("expired", [False, True])
def test_pool_stats_cancel_after_the_queue_decides(monkeypatch, expired):
    async def run():
        loop = asyncio.get_running_loop()
        pool = async_orm._Pool("default", None, {}, object, {})
        # Reserve all the places without opening a real connection.
        limit = async_orm._connection_limit
        pool.opened = limit
        with monkeypatch.context() as clock:
            # Charge five seconds for returning the slot if timing includes cleanup.
            clock.setattr(loop, "time", lambda: 10.0 if pool.opened == limit else 15.0)
            task = asyncio.create_task(pool.acquire())
            await asyncio.sleep(0)
            assert pool.counters.queued == 1
            if expired:
                pool.expirer.cancel()
                pool.waiting_since[0] -= async_orm._acquire_seconds + 1
                pool._expire_waiters(loop)
            else:
                pool._closed_one()
            # Cancel before the task can consume the exception or the slot.
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            pool.close()
            assert pool.opened == (limit if expired else limit - 1)
            assert pool.counters.timeouts == int(expired)
            assert pool.counters.cancelled == int(not expired)
            assert pool.counters.wait_seconds == 0

    with override_settings(BOLT_ORM_POOL_STATS=True):
        asyncio.run(run())


def test_pool_shutdown_and_cursor_completion_close_each_connection_once():
    """Closing the first connection gives the loop time to finish a cursor on the second."""
    pool = async_orm._Pool("default", None, {}, object, {})
    closed = []

    def connection(name, in_flight):
        link = object.__new__(async_orm._Connection)
        link.pool = pool
        link.closed = link.cancelling = link.suspect = False
        link.in_flight = in_flight
        link.abandoned = 0
        link.cancel_timer = None
        link.connection = SimpleNamespace(pgconn=SimpleNamespace(finish=lambda: closed.append(name)))
        pool.links.append(link)
        pool.opened += 1
        return link

    async def run():
        first = connection("first", 0)
        second = connection("second", 1)
        first.native = SimpleNamespace(close=lambda: pool.finished(second))
        second.native = SimpleNamespace(close=lambda: None)
        pool.close()
        assert first.closed and second.closed

    asyncio.run(run())
    assert sorted(closed) == ["first", "second"]
    assert pool.opened == 0
    assert not pool.links


def test_sqlite_only_keeps_django_query_construction(on_loop):
    original = (QuerySet.__init__, QuerySet._clone, QuerySet._filter_or_exclude, QuerySet.order_by)
    with TestClient(_api()):
        assert (QuerySet.__init__, QuerySet._clone, QuerySet._filter_or_exclude, QuerySet.order_by) == original


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_native_setting_requires_a_bool(value):
    with (
        override_settings(BOLT_ASYNC_ORM_NATIVE=value),
        pytest.raises(ImproperlyConfigured, match="BOLT_ASYNC_ORM_NATIVE must be a bool"),
    ):
        TestClient(_api())
    concurrency.check_pool_environment()


def test_batch_flush_uses_the_deferred_sync_function_when_available():
    """The libpq entry point can add Sync without an implicit socket write on 17+."""
    pq = psycopg.pq
    implementation = sys.modules[pq.PGconn.__module__]
    library = implementation.impl.pq if pq.__impl__ == "python" else ctypes.CDLL(implementation.__file__)
    sync = getattr(library, "PQsendPipelineSync", library.PQpipelineSync)
    addresses = async_orm._libpq_addresses(psycopg)
    assert addresses["PQpipelineSync"] == ctypes.cast(sync, ctypes.c_void_p).value
