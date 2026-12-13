"""Intercept ORM SQL independently of the public method that triggered it."""

import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import OperationalError, connections, models, transaction
from django.db.models.sql.constants import CURSOR
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import BlogPost, Tag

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
        # Django's own aexplain() has no Bolt method adapter.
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


def test_compiler_keeps_open_cursors_and_expression_sql_local(on_loop, statements):
    api = BoltAPI()
    compiled = []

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
        return list(
            pg._posts().annotate(value=Probe(output_field=models.IntegerField())).values_list("value", flat=True)
        )

    @api.get("/cursor")
    async def cursor():
        assert await read() == [7, 7, 7]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cursor")
        assert response.status_code == 200, response.text
    assert compiled == [7]
    assert len(statements) == 1


def test_compiler_never_replays_a_write_after_send(on_loop, statements, monkeypatch):
    api = BoltAPI()
    insert = async_orm._Pool.insert

    async def lose_response(*args):
        await insert(*args)
        raise OperationalError("lost reply")

    monkeypatch.setattr(async_orm._Pool, "insert", lose_response)

    @api.get("/save")
    async def save():
        with pytest.raises(OperationalError, match="lost reply"):
            await sync_to_async(Tag.objects.using(pg.ALIAS).create)(name="sent")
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
