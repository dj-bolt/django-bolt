"""Intercept ORM SQL independently of the public method that triggered it."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from contextlib import contextmanager

import pytest
from asgiref.sync import AsyncToSync, sync_to_async
from django.db import IntegrityError, NotSupportedError, OperationalError, connections, models, transaction
from django.db.backends.postgresql.compiler import (
    SQLAggregateCompiler,
    SQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler,
    SQLUpdateCompiler,
)
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models.sql.constants import CURSOR
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.asyncio import async_unsafe

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import BlogPost, Tag, User, UserProfile

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def statements(monkeypatch):
    sent = []
    execute = async_orm._Statement.execute

    def trace(statement, sql, params=None):
        sent.append((asyncio.get_running_loop(), statement.link.pool.alias, sql))
        return execute(statement, sql, params)

    monkeypatch.setattr(async_orm._Statement, "execute", trace)
    return sent


class Posts(models.QuerySet):
    def get(self, *args, **kwargs):
        # The override and the lazy foreign-key lookup must both run.
        return super().get(*args, **kwargs).author.name


@sync_to_async
def summarize():
    # This function is wrapped before Bolt starts. Neither the function
    # nor the two Django compilers it reaches need a method adapter.
    groups = pg._posts().values("published").annotate(n=models.Count("id")).order_by("published")
    return list(groups), groups.aggregate(total=models.Sum("n"))


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_custom_sync_code_and_queryset_override_share_loop_sql(on_loop, statements):
    api = BoltAPI()

    @api.get("/report")
    async def report():
        assert await summarize() == ([{"published": False, "n": 1}, {"published": True, "n": 2}], {"total": 3})
        assert await Posts(model=BlogPost, using=pg.ALIAS).aget(title="Loops") == "Ada"
        assert [(loop, alias) for loop, alias, _ in statements] == [(asyncio.get_running_loop(), pg.ALIAS)] * 4
        assert "GROUP BY" in statements[0][2]
        assert "SUM(" in statements[1][2]
        # Django's aexplain() delegates to the bound explain() method.
        assert await pg._posts().aexplain()
        assert len(statements) == 5 and statements[-1][2].startswith("EXPLAIN")
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/report")
        assert response.status_code == 200, response.text


def test_sync_transactions_and_execute_wrappers_keep_their_connection(on_loop, statements):
    api = BoltAPI()
    observed = []

    def record(execute, sql, params, many, context):
        observed.append(sql)
        return execute(sql, params, many, context)

    def read():
        with transaction.atomic(using=pg.ALIAS):
            pg._posts().filter(title="Pools").update(published=False)
            assert pg._posts().filter(published=True).count() == 1
            transaction.set_rollback(True, using=pg.ALIAS)
        with connections[pg.ALIAS].execute_wrapper(record):
            assert pg._posts().filter(published=True).count() == 2
        assert not statements
        assert pg._posts().count() == 3

    @api.get("/guard")
    async def guard():
        await sync_to_async(read)()
        return {"ok": True}

    with TestClient(api) as client:
        assert pg._posts().count() == 3
        response = client.get("/guard")
        assert response.status_code == 200, response.text
        assert pg._posts().count() == 3
    assert len(observed) == 1
    assert len(statements) == 1


def test_compiler_keeps_open_cursors_and_expression_sql_local(on_loop, statements, monkeypatch):
    api = BoltAPI()
    compiled = []
    executed = []
    execute = CursorWrapper.execute

    def observe(cursor, sql, params=None):
        # A database execute_wrapper would itself require the local cursor.
        if compiled and cursor.db.alias == pg.ALIAS:
            executed.append((threading.get_ident(), tuple(params)))
        return execute(cursor, sql, params)

    monkeypatch.setattr(CursorWrapper, "execute", observe)

    class Probe(models.Expression):
        def as_sql(self, compiler, connection):
            # Application SQL during compilation must use the real connection.
            assert connection is connections[pg.ALIAS]
            with connection.cursor() as cursor:
                cursor.execute("SELECT 7")
                compiled.append(cursor.fetchone()[0])
            return "%s", [compiled[-1]]

    @sync_to_async
    def read():
        rows = pg._posts().values_list("pk", flat=True)
        with rows.query.get_compiler(pg.ALIAS).execute_sql(CURSOR) as cursor:
            assert len(cursor.fetchall()) == 3
        assert len(list(rows.iterator(chunk_size=1))) == 3
        assert not statements
        rows = list(
            pg._posts().annotate(value=Probe(output_field=models.IntegerField())).values_list("value", flat=True)
        )
        # SQL inside the hook can change session state for this exact statement.
        assert executed == [(threading.get_ident(), (7,))]
        return rows

    @api.get("/cursor")
    async def cursor():
        assert await read() == [7, 7, 7]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cursor")
        assert response.status_code == 200, response.text
    assert compiled == [7]
    assert not statements


@pytest.mark.parametrize("direct", [True, False])
def test_compiler_never_replays_a_write_after_send(on_loop, statements, monkeypatch, direct):
    api = BoltAPI()
    insert = async_orm._Pool.insert

    async def lose_response(*args):
        await insert(*args)
        raise OperationalError("lost reply")

    monkeypatch.setattr(async_orm._Pool, "insert", lose_response)

    @api.get("/save")
    async def save():
        with pytest.raises(OperationalError, match="lost reply"):
            create = Tag.objects.using(pg.ALIAS).create
            if direct:
                await sync_to_async(create)(name="sent")
            else:
                await sync_to_async(lambda: create(name="sent"))()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/save")
            assert response.status_code == 200, response.text
        assert Tag.objects.using(pg.ALIAS).filter(name="sent").count() == 1
        assert len(statements) == 1
    finally:
        async_orm.configure()


def test_cancelled_sync_to_async_call_cannot_reuse_its_loop(on_loop, statements):
    api = BoltAPI()

    @api.get("/cancel")
    async def cancel():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        finished = asyncio.Event()
        release = threading.Event()
        rows = []

        @sync_to_async
        def slow_helper():
            loop.call_soon_threadsafe(started.set)
            try:
                if release.wait(timeout=5):
                    rows.append(pg._posts().count())
            finally:
                loop.call_soon_threadsafe(finished.set)

        task = asyncio.create_task(slow_helper())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await asyncio.wait_for(finished.wait(), timeout=5)
        assert rows == [3] and not statements
        assert await sync_to_async(pg._posts().count)() == 3
        assert len(statements) == 1
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cancel")
        assert response.status_code == 200, response.text


@contextmanager
def trace_compilation(*, builder=None):
    """Record successful builder and compiler calls with their executing threads."""
    from django_bolt import _orm_resolved  # noqa: PLC0415

    events = []
    methods = (SQLCompiler, SQLAggregateCompiler, SQLInsertCompiler, SQLUpdateCompiler, SQLDeleteCompiler)
    names = {cls.as_sql.__code__: cls.__name__ for cls in methods}
    names[AsyncToSync.__call__.__code__] = "handoff"

    def record(code, offset):
        events.append((names[code], threading.get_ident()))

    def compiled(code, offset, result):
        if result is None:
            return  # A decline is followed by another compilation path.
        name = type(sys._getframe(1).f_locals["compiler"]).__name__ if code is resolved else builder.__name__
        events.append((name, threading.get_ident()))

    resolved = _orm_resolved.compile_statement.__code__
    native = (resolved,) if builder is None else (resolved, builder.__code__)
    monitor = sys.monitoring
    tool = next(slot for slot in range(6) if monitor.get_tool(slot) is None)
    monitor.use_tool_id(tool, "compiler thread test")
    try:
        monitor.register_callback(tool, monitor.events.PY_START, record)
        monitor.register_callback(tool, monitor.events.PY_RETURN, compiled)
        for code in native:
            monitor.set_local_events(tool, code, monitor.events.PY_RETURN)
        for code in names:
            monitor.set_local_events(tool, code, monitor.events.PY_START)
        yield events
    finally:
        for code in names:
            monitor.set_local_events(tool, code, 0)
        for code in native:
            monitor.set_local_events(tool, code, 0)
        monitor.register_callback(tool, monitor.events.PY_RETURN, None)
        monitor.register_callback(tool, monitor.events.PY_START, None)
        monitor.free_tool_id(tool)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_intercepted_compiler_and_io_share_one_return_to_the_loop(on_loop, statements):
    api = BoltAPI()

    @sync_to_async
    def work():
        qs = pg._posts()
        item = qs.select_related("author").get(title="Loops")
        assert item.author.name == "Ada"
        assert qs.filter(published=True).count() == 2
        groups = qs.values("published").annotate(n=models.Count("id"))
        assert groups.aggregate(total=models.Sum("n")) == {"total": 3}
        return threading.get_ident()

    @api.get("/compile")
    async def compile_on_loop():
        owner = threading.get_ident()
        with trace_compilation() as calls:
            worker = await work()
        assert owner != worker
        assert len(statements) == 3
        assert [thread for name, thread in calls if name == "handoff"] == [worker] * 3
        compiled = [(name, thread) for name, thread in calls if name != "handoff"]
        assert ("SQLAggregateCompiler", owner) in compiled, calls
        assert ("SQLCompiler", owner) in compiled
        assert all(thread == owner for _, thread in compiled), calls
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/compile")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_related_field_ordering_compiles_on_the_caller_loop(on_loop, statements, monkeypatch):
    api = BoltAPI()
    order = models.F("author__name").desc(nulls_last=True)

    @sync_to_async
    def read():
        rows = pg._posts().values_list("title", flat=True)
        return [list(rows), list(rows.order_by(models.F("author__name"), "title"))]

    @api.get("/order")
    async def ordered():
        owner = threading.get_ident()
        with monkeypatch.context() as patch, trace_compilation() as calls:
            patch.setattr(BlogPost._meta, "ordering", [order, "title"])
            assert await read() == [["Pools", "Lanes", "Loops"], ["Lanes", "Loops", "Pools"]]
        assert len(statements) == 2
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner, owner]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/order")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_django_compiles_windows_over_projected_columns_on_the_loop(on_loop, statements):
    api = BoltAPI()

    @sync_to_async
    def read():
        window = models.Window(
            models.Count("pk"),
            order_by=models.F("pk").asc(),
            frame=models.RowRange(start=-1, end=0, exclusion=models.WindowFrameExclusion.CURRENT_ROW),
        )
        rows = pg._probes().annotate(n=window).order_by("pk")
        return list(rows.values_list("label", "n"))

    @api.get("/project")
    async def project():
        owner = threading.get_ident()
        with trace_compilation() as calls:
            assert await read() == [("a", 0), ("b", 1)]
        assert len(statements) == 1
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/project")
        assert response.status_code == 200, response.text


def test_write_compilation_preserves_returning_and_row_counts(on_loop, statements):
    api = BoltAPI()

    @sync_to_async
    def work():
        tags = Tag.objects.using(pg.ALIAS)
        obj = tags.create(name="compiled")
        assert obj.pk
        qs = tags.filter(pk=obj.pk)
        assert qs.update(description="present") == 1
        assert qs._raw_delete(pg.ALIAS) == 1
        assert qs.update(description="absent") == 0

    @api.get("/write")
    async def write():
        with trace_compilation() as calls:
            await work()
        compiled = [(name, thread) for name, thread in calls if name != "handoff"]
        assert [name for name, _ in compiled] == [
            "SQLInsertCompiler",
            "SQLUpdateCompiler",
            "SQLDeleteCompiler",
            "SQLUpdateCompiler",
        ]
        assert all(thread == threading.get_ident() for _, thread in compiled), calls
        assert len(statements) == 4
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/write")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


def test_compiler_keeps_metadata_for_empty_predicates(on_loop, statements):
    api = BoltAPI()

    @sync_to_async
    def read():
        posts = pg._posts()
        assert posts.in_bulk(iter([])) == {}
        assert list(posts.select_related("author").filter(pk__in=[])) == []
        assert list(posts.values_list("title", flat=True).filter(pk__in=[])) == []

    @api.get("/empty")
    async def empty():
        await read()
        assert not statements
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/empty")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_intercepted_query_capture_logs_on_the_owning_thread(on_loop, statements, caplog):
    api = BoltAPI()
    name = "O'Reilly"

    def captured():
        db = connections[pg.ALIAS]
        with CaptureQueriesContext(db) as log:
            assert not Tag.objects.using(pg.ALIAS).filter(name=name).exists()
            with pytest.raises(IntegrityError):
                Tag.objects.using(pg.ALIAS).create(name="rust")
        return [entry["sql"] for entry in log], threading.get_ident()

    # Get the backend's formatting of a success and a failed write.
    expected, _ = captured()
    assert len(expected) == 2
    caplog.set_level(logging.DEBUG, logger="django.db.backends")

    @api.get("/capture")
    async def capture():
        # Exclude server setup and the pool's own connection initialization.
        await pg._posts().acount()
        caplog.clear()
        statements.clear()
        with trace_compilation() as calls:
            sql, worker = await sync_to_async(captured)()
        assert sql == expected
        records = [r for r in caplog.records if r.name == "django.db.backends"]
        assert [r.sql for r in records] == expected
        assert all(r.thread == worker and r.duration > 0 for r in records)
        assert [verb.split()[0] for _, _, verb in statements] == ["SELECT", "INSERT"]
        assert all(t == threading.get_ident() for name, t in calls if name != "handoff")
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/capture")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


def test_debug_mode_records_sql_on_the_calling_sync_connection(on_loop, statements):
    api = BoltAPI()

    def read():
        db = connections[pg.ALIAS]
        before = len(db.queries)
        assert pg._posts().filter(title="Loops").count() == 1
        return db.queries[before:]

    @api.get("/debug")
    async def capture():
        await pg._posts().acount()
        statements.clear()
        local = connections[pg.ALIAS]
        start = len(local.queries)
        queries = await sync_to_async(read)()
        assert len(queries) == 1 and "'Loops'" in queries[0]["sql"]
        assert len(statements) == 1 and len(local.queries) == start
        return {"ok": True}

    with override_settings(DEBUG=True), TestClient(api) as client:
        response = client.get("/debug")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("wrapped_replacement", [False, True])
def test_capture_counts_a_reconnected_read_once(on_loop, wrapped_replacement):
    api = BoltAPI()
    wrapped = []

    def wrapper(execute, sql, params, many, context):
        return execute(sql, params, many, context)

    def add_wrapper(sender, connection, **kwargs):
        if connection.alias == pg.ALIAS and connection is not connections[pg.ALIAS]:
            connection.execute_wrappers.append(wrapper)
            wrapped.append(True)

    def read():
        with CaptureQueriesContext(connections[pg.ALIAS]) as log:
            assert pg._posts().filter(title="Loops").count() == 1
        return list(log)

    @api.get("/warm")
    async def warm():
        return {"count": await pg._posts().acount()}

    @api.get("/capture")
    async def capture():
        return {"queries": await sync_to_async(read)()}

    with TestClient(api) as client:
        assert client.get("/warm").json() == {"count": 3}
        connections[pg.ALIAS].close()
        assert pg.terminate_backends(on_loop.params, on_loop.application_name) >= 1
        if wrapped_replacement:
            connection_created.connect(add_wrapper)
        try:
            response = client.get("/capture")
        finally:
            connection_created.disconnect(add_wrapper)
        assert response.status_code == 200, response.text
        assert bool(wrapped) is wrapped_replacement
        queries = response.json()["queries"]
        assert len(queries) == 1 and "'Loops'" in queries[0]["sql"]


def test_compilation_respects_connection_local_backend_features(on_loop, statements, monkeypatch):
    api = BoltAPI()

    @sync_to_async
    def read():
        db = connections[pg.ALIAS]
        with monkeypatch.context() as changes:
            changes.setattr(db.features, "supports_aggregate_filter_clause", False)
            return pg._posts().aggregate(n=models.Count("pk", filter=models.Q(published=True)))

    @api.get("/features")
    async def features():
        assert await read() == {"n": 2}
        assert len(statements) == 1 and "CASE WHEN" in statements[0][-1]
        assert (await pg._posts().aaggregate(n=models.Count("pk", filter=models.Q(published=True)))) == {"n": 2}
        assert "FILTER (WHERE" in statements[1][-1]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/features")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@isolate_apps()
def test_deferred_parameter_encoding_stays_on_the_sync_thread(on_loop):
    class Encoder(json.JSONEncoder):
        @async_unsafe
        def default(self, value):
            if type(value) is bytes:
                return value.decode()
            return super().default(value)

    class EncodedPayload(models.Model):
        payload = models.JSONField(encoder=Encoder)

        class Meta:
            app_label = "loop_interception"

    api = BoltAPI()
    items = EncodedPayload.objects.using(pg.ALIAS)
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(EncodedPayload)

    @sync_to_async
    def load():
        data = {"name": b"one"}
        item = items.create(payload=data)
        assert items.get(payload=data).pk == item.pk

    @api.get("/custom-encoder")
    async def custom():
        await load()
        assert (await items.aget(payload={"name": b"one"})).payload == {"name": "one"}
        await items.acreate(payload={"name": b"two"})
        assert await items.filter(payload={"name": b"two"}).acount() == 1
        tags = Tag.objects.using(pg.ALIAS)
        payload = models.Value({"name": b"bulk"}, output_field=models.JSONField(encoder=Encoder))
        encoded = models.functions.Cast(payload, models.TextField())
        await tags.abulk_create([Tag(name="plain"), Tag(name="encoded", description=encoded)], batch_size=1)
        assert json.loads((await tags.aget(name="encoded")).description) == {"name": "bulk"}
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/custom-encoder")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize(
    "operation", ["iterator", "bulk_update", "atomic_read", "atomic_write", "atomic_cursor", "lease"]
)
def test_encoding_before_cursor_or_transaction(on_loop, operation):
    api = BoltAPI()
    encoded_on = []

    class Encoder(json.JSONEncoder):
        def default(self, value):
            if type(value) is bytes:
                encoded_on.append(threading.get_ident())
                return value.decode()
            return super().default(value)

    @api.get("/encode")
    async def encode():
        tags = Tag.objects.using(pg.ALIAS)
        payload = models.Value({"name": b"two"}, output_field=models.JSONField(encoder=Encoder))
        encoded = models.functions.Cast(payload, models.TextField())
        query = tags.filter(name="rust").annotate(text=encoded)
        if operation == "iterator":
            rows = [row async for row in query.aiterator(chunk_size=1)]
            assert json.loads(rows[0].text) == {"name": "two"}
        elif operation == "bulk_update":
            first, second = [row async for row in tags.order_by("pk")[:2]]
            first.description = "plain"
            second.description = encoded
            assert await tags.abulk_update([first, second], ["description"], batch_size=1) == 2
            assert json.loads((await tags.aget(pk=second.pk)).description) == {"name": "two"}
        elif operation == "lease":
            async with async_orm.transaction(pg.ALIAS) as tx:
                with pytest.raises(NotSupportedError):
                    await tx.update(tags.filter(name="rust"), description=encoded)
                assert await tx.fetch("SELECT 1") == [(1,)]
        else:
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    if operation == "atomic_read":
                        await query.aget()
                    elif operation == "atomic_write":
                        await tags.filter(name="rust").aupdate(description=encoded)
                    else:
                        async for _ in query.aiterator(chunk_size=1):
                            pass
                assert await tags.filter(name="rust").aexists()
        assert threading.get_ident() not in encoded_on
        assert len(encoded_on) == int(operation in ("iterator", "bulk_update"))
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/encode")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_reverse_selection_and_extra_alias_use_the_loop_compiler(on_loop, statements):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(User)
        editor.create_model(UserProfile)
    users = User.objects.using(pg.ALIAS)
    ada = users.create(username="Ada", email="ada@example.com")
    users.create(username="Bob", email="bob@example.com")
    UserProfile.objects.using(pg.ALIAS).create(user=ada, bio="Hello")
    api = BoltAPI()

    @sync_to_async
    def read():
        rows = users.select_related("profile").order_by("username")
        first, second = list(rows)
        assert first.profile.user is first and first.profile.bio == "Hello"
        with pytest.raises(UserProfile.DoesNotExist):
            _ = second.profile
        aliases = users.extra(select={"priority": "CASE WHEN username = %s THEN 0 ELSE 1 END"}, select_params=["Bob"])
        assert list(aliases.order_by("priority").values_list("username", flat=True)) == ["Bob", "Ada"]

    @api.get("/related")
    async def related():
        owner = threading.get_ident()
        with trace_compilation() as calls:
            await read()
        assert len(statements) == 2
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner, owner]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/related")
        assert response.status_code == 200, response.text
