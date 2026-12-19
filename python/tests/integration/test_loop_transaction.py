"""Native transactions lease one connection on the Bolt worker."""

import asyncio

import pytest
from django.db import DataError, IntegrityError
from django.db.transaction import TransactionManagementError

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres

_INSERT = f'INSERT INTO "{Tag._meta.db_table}" (name, description) VALUES (%s, %s)'
_FIND = f'SELECT description FROM "{Tag._meta.db_table}" WHERE name = %s'


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_transaction_commits_and_isolates_session(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/commit")
    async def commit():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.transaction(pg.ALIAS) as tx:
            [(pid,)] = await tx.fetch("SELECT pg_backend_pid()")
            assert await tx.execute(_INSERT, ("local", "value's")) == 1
            assert await tx.fetch(_FIND, ("local",)) == [("value's",)]
            assert await tx.fetch(_INSERT + " RETURNING name", ("other", "text")) == [("other",)]
            assert not await tags.filter(name="local").aexists()
            assert await tx.fetch("SELECT pg_backend_pid()") == [(pid,)]
            with pytest.raises(TransactionManagementError, match="Nested"):
                async with async_orm.transaction(pg.ALIAS):
                    pytest.fail("nested transaction")
            with pytest.raises(TransactionManagementError, match="task"):
                await asyncio.create_task(tx.fetch("SELECT 1"))
        with pytest.raises(TransactionManagementError, match="ended"):
            await tx.execute(_INSERT, ("late", "no"))
        assert (await tags.aget(name="local")).description == "value's"
        async with async_orm.transaction(pg.ALIAS) as next_tx:
            assert await next_tx.fetch("SELECT pg_backend_pid()") == [(pid,)]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/commit").json() == {"ok": True}


def test_transaction_rolls_back_on_exceptions_and_caught_failures(on_loop):
    api = BoltAPI()

    @api.get("/rollback")
    async def rollback():
        with pytest.raises(ValueError, match="abort"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, ("aborted", "x"))
                raise ValueError("abort")
        with pytest.raises(IntegrityError):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, ("dup", "x"))
                await tx.execute(_INSERT, ("dup", "y"))
        with pytest.raises(TransactionManagementError, match="rolled back"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, ("failed", "x"))
                with pytest.raises(DataError):
                    await tx.fetch("SELECT 1 / 0")
                with pytest.raises(TransactionManagementError, match="Leave"):
                    await tx.fetch("SELECT 42")
        with pytest.raises(TransactionManagementError, match="single"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, ("controlled", "x"))
                await tx.execute("  COMMIT")
        tags = Tag.objects.using(pg.ALIAS)
        assert not await tags.filter(name__in=["aborted", "dup", "failed", "controlled"]).aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/rollback").json() == {"ok": True}


def test_concurrent_transactions_are_independent(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    api = BoltAPI()

    @api.get("/concurrent")
    async def concurrent():
        ready = asyncio.Barrier(2)

        async def insert(own, other):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, (own, "new"))
                await ready.wait()
                assert await tx.fetch(_FIND, (own,)) == [("new",)]
                assert await tx.fetch(_FIND, (other,)) == []
                await ready.wait()
                [(pid,)] = await tx.fetch("SELECT pg_backend_pid()")
                return pid

        async with asyncio.timeout(5):
            first, second = await asyncio.gather(insert("a", "b"), insert("b", "a"))
        assert first != second
        assert await Tag.objects.using(pg.ALIAS).filter(name__in=["a", "b"]).acount() == 2
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/concurrent").json() == {"ok": True}


def test_cancelled_statement_releases_transaction_slot(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/cancel")
    async def cancel():
        ready = asyncio.Event()

        async def insert():
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.execute(_INSERT, ("interrupted", "x"))
                ready.set()
                await tx.fetch("SELECT pg_sleep(2)")

        async with asyncio.timeout(5):
            task = asyncio.create_task(insert())
            await ready.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with async_orm.transaction(pg.ALIAS) as tx:
                assert await tx.fetch(_FIND, ("interrupted",)) == []
                assert await tx.execute(_INSERT, ("replacement", "x")) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/cancel").json() == {"ok": True}
