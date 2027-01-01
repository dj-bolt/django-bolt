"""Bolt commit hooks run exactly once after a successful outer transaction."""

import asyncio
import threading

import pytest
from django.db import IntegrityError
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


@pytest.mark.parametrize("scope", ["transaction", "atomic"])
def test_commit_hooks_run_in_order_after_releasing_the_lease(writes, monkeypatch, scope):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/hooks")
    async def hooks():
        tags = Tag.objects.using(pg.ALIAS)
        owner = asyncio.current_task()
        thread = threading.get_ident()
        seen = []

        def from_thread():
            assert threading.get_ident() != thread
            seen.append(tags.get(name="rust").description)

        async def from_loop():
            assert asyncio.current_task() is owner
            with pytest.raises(TransactionManagementError, match="ended"):
                tx.on_commit(from_thread)
            # A lease held through callbacks would deadlock on this acquisition.
            async with async_orm.atomic(pg.ALIAS) as inner:
                seen.append((await inner.get(tags, name="rust")).description)
                inner.on_commit(lambda: seen.append("inner"))

        async def decorated():
            seen.append("wrapped")

        async with asyncio.timeout(5):
            async with getattr(async_orm, scope)(pg.ALIAS) as tx:
                await tx.update(tags.filter(name="rust"), description="committed")
                tx.on_commit(from_thread)
                await async_orm.on_commit(from_loop, using=pg.ALIAS)
                tx.on_commit(lambda: decorated())
                assert seen == []
        assert seen == ["committed", "committed", "inner", "wrapped"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/hooks").json() == {"ok": True}


def test_rollback_discards_hooks_only_from_rolled_back_savepoints(writes):
    api = BoltAPI()

    @api.get("/nested")
    async def nested():
        seen = []
        async with async_orm.atomic(pg.ALIAS) as tx:
            tx.on_commit(lambda: seen.append("before"))
            with pytest.raises(ValueError, match="cancel"):
                async with async_orm.atomic(pg.ALIAS):
                    tx.on_commit(lambda: seen.append("rollback"))
                    async with tx.savepoint():
                        tx.on_commit(lambda: seen.append("rollback child"))
                    raise ValueError("cancel")
            async with tx.savepoint():
                tx.on_commit(lambda: seen.append("caught failure"))
                with pytest.raises(IntegrityError):
                    await tx.update(Tag.objects.using(pg.ALIAS).filter(name="rust"), name="django")
                with pytest.raises(TransactionManagementError, match="Leave"):
                    tx.on_commit(lambda: seen.append("broken"))
            async with async_orm.atomic(pg.ALIAS):
                await async_orm.on_commit(lambda: seen.append("nested success"), using=pg.ALIAS)
            tx.on_commit(lambda: seen.append("after"))
            assert seen == []
        assert seen == ["before", "nested success", "after"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/nested").json() == {"ok": True}


def test_rollback_and_failed_commit_discard_all_callbacks(on_loop):
    api = BoltAPI()

    @api.get("/abort")
    async def abort():
        seen = []
        with pytest.raises(ValueError, match="cancel"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                async with tx.savepoint():
                    tx.on_commit(lambda: seen.append("aborted"))
                raise ValueError("cancel")
        with pytest.raises(IntegrityError):
            async with async_orm.transaction(pg.ALIAS) as tx:
                # Django's deferred FK is checked only at COMMIT on PostgreSQL.
                post = BlogPost.objects.using(pg.ALIAS).filter(title="Loops")
                assert await tx.update(post, author_id=-1) == 1
                tx.on_commit(lambda: seen.append("invalid reference"))
        assert seen == []
        assert (await post.aget()).author_id != -1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/abort").json() == {"ok": True}


def test_robust_callbacks_log_and_continue_while_default_failure_propagates(on_loop, caplog):
    api = BoltAPI()

    @api.get("/errors")
    async def errors():
        seen = []

        async def async_error():
            raise RuntimeError("async hook failed")

        def sync_error():
            raise ValueError("sync hook failed")

        await async_orm.on_commit(sync_error, using=pg.ALIAS, robust=True)
        rust = Tag.objects.using(pg.ALIAS).filter(name="rust")
        with pytest.raises(RuntimeError, match="async hook failed"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.update(rust, description="durable")
                tx.on_commit(sync_error, robust=True)
                tx.on_commit(async_error, robust=True)
                tx.on_commit(lambda: seen.append("continue"))
                tx.on_commit(async_error)
                tx.on_commit(lambda: seen.append("skipped"))
        assert seen == ["continue"]
        assert (await rust.aget()).description == "durable"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/errors").json() == {"ok": True}
    assert "in on_commit() (sync hook failed)" in caplog.text
    assert "in on_commit() during transaction (sync hook failed)" in caplog.text
    assert "in on_commit() during transaction (async hook failed)" in caplog.text


def test_on_commit_immediate_mode_and_registration_guards(on_loop):
    api = BoltAPI()

    @api.get("/guards")
    async def guards():
        seen = []

        async def immediate():
            seen.append("immediate")

        await async_orm.on_commit(immediate, using=pg.ALIAS)
        assert seen == ["immediate"]
        with pytest.raises(TypeError, match="callable"):
            await async_orm.on_commit(None)
        async with async_orm.transaction(pg.ALIAS) as tx:
            with pytest.raises(TypeError, match="callable"):
                tx.on_commit(None)
            with pytest.raises(TransactionManagementError, match="database"):
                await async_orm.on_commit(immediate, using="default")
            with pytest.raises(TransactionManagementError, match="task"):
                await asyncio.create_task(async_orm.on_commit(immediate, using=pg.ALIAS))
        with pytest.raises(TransactionManagementError, match="ended"):
            tx.on_commit(immediate)
        assert seen == ["immediate"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/guards").json() == {"ok": True}
