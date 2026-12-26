"""A nested loop write uses a savepoint, never a second transaction."""

import asyncio
import contextvars

import pytest
from django.db import IntegrityError, NotSupportedError, connections
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt._orm_transaction import active_atomic, allow_fallback, write_transaction
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_savepoint_recovers_after_database_failure_inside_or_outside_block(on_loop):
    api = BoltAPI()

    @api.get("/savepoint")
    async def recover():
        tags = Tag.objects.using(pg.ALIAS)
        rust = tags.filter(name="rust")
        async with async_orm.transaction(pg.ALIAS) as tx:
            assert active_atomic() is None
            await tx.update(rust, description="outer")
            with pytest.raises(IntegrityError):
                async with tx.savepoint() as inner:
                    assert inner is tx
                    await inner.update(rust, description="first attempt")
                    await inner.update(rust, name="django")
            assert (await tx.get(rust)).description == "outer"
            async with tx.savepoint():
                await tx.update(rust, description="second attempt")
                with pytest.raises(IntegrityError):
                    await tx.update(rust, name="django")
                with pytest.raises(TransactionManagementError, match="Leave"):
                    await tx.all(tags)
            assert (await tx.get(rust)).description == "outer"
            async with tx.savepoint():
                await tx.update(rust, description="committed")
                with pytest.raises(ValueError, match="abort"):
                    async with tx.savepoint():
                        await tx.update(rust, description="discarded")
                        raise ValueError("abort")
            assert (await tx.get(rust)).description == "committed"
            assert (await rust.aget()).description == ""
        assert (await rust.aget()).description == "committed"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/savepoint").json() == {"ok": True}


def test_nested_atomic_and_multistatement_writes_reuse_outer_lease(writes, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/nest")
    async def nested():
        rust = Tag.objects.using(pg.ALIAS).filter(name="rust")
        with pytest.raises(RuntimeError, match="rollback"):
            async with async_orm.atomic(pg.ALIAS) as tx:
                assert active_atomic() is tx
                pid = await tx.fetch("SELECT pg_backend_pid()")
                await tx.update(rust, description="outer")
                with pytest.raises(IntegrityError):
                    async with async_orm.atomic(pg.ALIAS) as inner:
                        assert inner is tx
                        assert await inner.fetch("SELECT pg_backend_pid()") == pid
                        await inner.update(rust, description="nested")
                        await inner.update(rust, name="django")
                assert (await tx.get(rust)).description == "outer"
                async with write_transaction(pg.ALIAS) as writer:
                    assert writer is tx
                    await writer.update(rust, description="inner")
                assert (await tx.get(rust)).description == "inner"
                raise RuntimeError("rollback")
        assert active_atomic() is None
        assert (await rust.aget()).description == ""
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/nest").json() == {"ok": True}


def test_atomic_rejects_other_alias_task_and_stale_context(writes):
    api = BoltAPI()

    @api.get("/guard")
    async def guard():
        async def child():
            with pytest.raises(TransactionManagementError, match="task"):
                active_atomic()

        async with async_orm.atomic(pg.ALIAS) as tx:
            copied = contextvars.copy_context()
            pool = tx.orm_pool
            wrapper = connections[pg.ALIAS]
            with pytest.raises(TransactionManagementError, match="database"):
                async with async_orm.atomic("default"):
                    pytest.fail("different database")
            with pytest.raises(TransactionManagementError, match="database"):
                async with write_transaction("default"):
                    pytest.fail("different database")
            with pytest.raises(TransactionManagementError, match="database"):
                await pool.fetch(connections["default"], "SELECT 1", ())
            with pytest.raises(NotSupportedError, match="thread"):
                allow_fallback()
            await asyncio.create_task(child())
            assert await pool.fetch(wrapper, "SELECT 1", ()) == [(1,)]
        with pytest.raises(TransactionManagementError, match="ended"):
            copied.run(active_atomic)
        with pytest.raises(TransactionManagementError, match="ended"):
            await pool.fetch(wrapper, "SELECT 1", ())
        allow_fallback()
        async with async_orm.transaction(pg.ALIAS):
            assert active_atomic() is None
            with pytest.raises(TransactionManagementError, match="Nested"):
                async with async_orm.atomic(pg.ALIAS):
                    pytest.fail("nested explicit transaction")
            with pytest.raises(NotSupportedError):
                async with write_transaction(pg.ALIAS):
                    pytest.fail("ordinary ORM operation would share explicit transaction")
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/guard").json() == {"ok": True}


def test_atomic_requires_opt_in_writes(on_loop):
    api = BoltAPI()

    @api.get("/disabled")
    async def disabled():
        with pytest.raises(NotSupportedError, match="BOLT_ASYNC_ORM_WRITES_ON_LOOP"):
            async with async_orm.atomic(pg.ALIAS):
                pytest.fail("atomic requires writes")
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/disabled").json() == {"ok": True}
