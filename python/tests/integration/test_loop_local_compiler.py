"""A sync transaction owns its cursor even when Bolt compiles the SQL."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.db import IntegrityError, connections, transaction
from django.db.models.sql.constants import CURSOR
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from django_bolt import BoltAPI, _orm_resolved, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("explicit_atomic", [False, True])
def test_worker_keeps_the_connection_and_matches_native_statements(on_loop, monkeypatch, explicit_atomic):
    api = BoltAPI()
    native = []
    dispatched = []
    compiled = _orm_resolved.compile_statement
    execute = async_orm._Statement.execute

    def capture(compiler, **kwargs):
        result = compiled(compiler, **kwargs)
        if result is not None:
            for sql, _ in result if isinstance(result, list) else (result,):
                native.append((threading.get_ident(), compiler.connection, sql))
        return result

    def submit(statement, sql, params=None):
        dispatched.append(sql)
        return execute(statement, sql, params)

    monkeypatch.setattr(_orm_resolved, "compile_statement", capture)
    monkeypatch.setattr(async_orm._Statement, "execute", submit)

    @sync_to_async
    def run():
        db = connections[pg.ALIAS]
        tags = Tag.objects.using(pg.ALIAS)
        observed = []

        def wrapper(execute, sql, params, many, context):
            if sql.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
                observed.append((threading.get_ident(), context["connection"], sql))
            return execute(sql, params, many, context)

        def exercise():
            tag = tags.create(name="worker-held")
            assert tag.pk is not None
            assert tags.filter(pk=tag.pk).update(description="updated") == 1
            row = tags.select_for_update(no_key=True).get(pk=tag.pk)
            assert row.description == "updated"
            assert tags.filter(pk=tag.pk)._raw_delete(pg.ALIAS) == 1
            assert not tags.filter(pk=tag.pk).exists()
            tag = tags.create(name="rollback")
            return tag.pk

        with db.execute_wrapper(wrapper):
            if explicit_atomic:
                with transaction.atomic(using=pg.ALIAS):
                    pk = exercise()
                    transaction.set_rollback(True, using=pg.ALIAS)
            else:
                db.set_autocommit(False)
                try:
                    pk = exercise()
                finally:
                    db.rollback()
                    db.set_autocommit(True)
            assert not tags.filter(pk=pk).exists()
            rows = pg._posts().values_list("pk", flat=True).order_by("pk")
            with rows.query.get_compiler(pg.ALIAS).execute_sql(CURSOR) as cursor:
                ids = [row[0] for row in cursor.fetchall()]
            assert len(ids) == 3
            assert list(rows.iterator(chunk_size=1)) == ids

        assert len(native) == len(observed) == 9
        assert "FOR NO KEY UPDATE" in native[2][2]
        for (thread, conn, sql), (owner, actual, sent) in zip(native, observed, strict=True):
            assert thread == owner == threading.get_ident()
            assert conn is db is actual
            assert sql is sent
        return threading.get_ident()

    @api.get("/owner")
    async def owner():
        assert await run() != threading.get_ident()
        assert not dispatched
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/owner")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_empty_queries_keep_result_metadata_after_rollback(on_loop):
    api = BoltAPI()

    @sync_to_async
    def run():
        db = connections[pg.ALIAS]
        tags = Tag.objects.using(pg.ALIAS)
        posts = pg._posts()
        with transaction.atomic(using=pg.ALIAS):
            pending = tags.create(name="before-savepoint")
            with pytest.raises(IntegrityError), transaction.atomic(using=pg.ALIAS):
                tags.create(name=pending.name)
            with CaptureQueriesContext(db) as queries:
                empty = posts.filter(pk__in=[])
                assert list(empty.select_related("author")) == []
                assert list(empty.values_list("title", flat=True)) == []
                assert list(posts.none().union(posts.none())) == []
                assert list(empty.iterator(chunk_size=1)) == []
            assert not queries
            assert tags.get(pk=pending.pk).name == pending.name
            transaction.set_rollback(True, using=pg.ALIAS)
        assert not tags.filter(pk=pending.pk).exists()

    @api.get("/empty")
    async def empty():
        await run()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/empty")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("scope", ["thread", "nested"])
def test_native_compilation_stays_with_sync_and_reentrant_connections(on_loop, monkeypatch, scope):
    api = BoltAPI()
    compile_statement = _orm_resolved.compile_statement
    statements = []

    def capture(compiler, **kwargs):
        result = compile_statement(compiler, **kwargs)
        if result is not None and compiler.query.model is Tag:
            statements.append((threading.get_ident(), compiler.connection))
        return result

    def unexpected(*args, **kwargs):
        raise AssertionError("A thread-owned transaction dispatched SQL to the loop")

    monkeypatch.setattr(_orm_resolved, "compile_statement", capture)
    monkeypatch.setattr(async_orm._Statement, "execute", unexpected)

    async def reenter(pk):
        tags = Tag.objects.using(pg.ALIAS)
        assert (await tags.aget(pk=pk)).name == "transaction-only"
        assert await tags.filter(pk=pk).aupdate(name="changed") == 1

    def owner():
        db = connections[pg.ALIAS]
        tags = Tag.objects.using(pg.ALIAS)
        try:
            with transaction.atomic(using=pg.ALIAS):
                row = tags.create(name="transaction-only")
                if scope == "nested":
                    async_to_sync(reenter)(row.pk)
                else:
                    assert tags.get(pk=row.pk).name == "transaction-only"
                    assert tags.filter(pk=row.pk).update(name="changed") == 1
                assert tags.get(pk=row.pk).name == "changed"
                transaction.set_rollback(True, using=pg.ALIAS)
            assert statements == [(threading.get_ident(), db)] * 4
        finally:
            db.close()

    @api.get("/owner")
    async def run():
        if scope == "nested":
            await sync_to_async(owner)()
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(pool, owner), timeout=10)
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/owner")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()
