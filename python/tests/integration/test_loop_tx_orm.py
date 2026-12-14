"""Explicit QuerySets in a transaction must use the same PostgreSQL lease as raw SQL."""

from __future__ import annotations

import asyncio

import pytest
from django.db import IntegrityError, NotSupportedError, ProgrammingError, connections, router
from django.db.models import Count, F, QuerySet
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_atomic_compound_queries_read_uncommitted_rows_on_the_lease(on_loop):
    api = BoltAPI()

    @api.get("/combined")
    async def combined():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS) as tx:
            assert await tx.update(tags.filter(name="rust"), name="pending") == 1
            names = tags.values_list("name", flat=True)
            pending = names.filter(name="pending")
            django = names.filter(name="django")
            both = names.filter(name__in=("pending", "django"))
            assert [name async for name in pending.union(django).order_by("name")] == ["django", "pending"]
            assert [name async for name in pending.intersection(both)] == ["pending"]
            assert [name async for name in both.difference(django)] == ["pending"]
            assert [name async for name in pending.union(django).difference(django)] == ["pending"]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/combined")
        assert response.status_code == 200, response.text
    assert Tag.objects.using(pg.ALIAS).filter(name="pending").exists()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_transaction_recognizes_keywords_before_punctuation_and_rejects_control(on_loop):
    api = BoltAPI()

    @api.get("/keywords")
    async def keywords():
        async with async_orm.transaction(pg.ALIAS) as tx:
            assert await tx.fetch(" vAlUeS(%s)", [1]) == [(1,)]
            assert await tx.fetch("SELECT';'") == [(";",)]
            for sql in ("((COMMIT))", "ROLLBACK;", "SELECTED", "VALUES_1", "SELECT1", "TABLE$1", "  "):
                with pytest.raises(TransactionManagementError, match="single"):
                    async with tx.savepoint():
                        await tx.execute(sql)
            with pytest.raises(ProgrammingError):
                async with tx.savepoint():
                    await tx.fetch("SELECT(1); COMMIT")
            assert await tx.fetch("SELECT(2)") == [(2,)]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/keywords")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_transactional_queries_see_only_their_session_and_commit(on_loop):
    api = BoltAPI()

    @api.get("/commit")
    async def commit():
        tags = Tag.objects.using(pg.ALIAS)
        rust = tags.filter(name="rust")
        cached = [tag async for tag in rust]
        async with async_orm.transaction(pg.ALIAS) as tx:
            assert await tx.update(tags.filter(name="rust"), description=F("name")) == 1
            assert await tx.update(tags.none(), name="empty") == 0
            assert (await tx.all(rust))[0].description == "rust"
            assert (await tx.get(tags, name="rust")).description == "rust"
            assert cached[0].description == ""
            assert rust._result_cache == cached
            assert (await tags.aget(name="rust")).description == ""
            assert await tx.fetch(f'SELECT description FROM "{Tag._meta.db_table}" WHERE name = %s', ("rust",)) == [
                ("rust",)
            ]
            assert await tx.update(rust, description="Bolt's") == 1
            assert rust._result_cache is None
            assert await tx.get(tags.values_list("description", flat=True), name="rust") == "Bolt's"
            assert await tx.get(tags.values("name"), name="django") == {"name": "django"}
            assert await tx.all(tags.filter(pk__in=[])) == []
            assert await tx.all(tags.filter(name__in=["rust", "django"]).order_by("name").values_list("name")) == [
                ("django",),
                ("rust",),
            ]
            with pytest.raises(Tag.DoesNotExist):
                await tx.get(tags, name="missing")
            with pytest.raises(Tag.MultipleObjectsReturned, match="more than 20"):
                await tx.get(tags)
            posts = BlogPost.objects.using(pg.ALIAS)
            post = await tx.get(posts.select_related("author"), title="Loops")
            assert post.author.name == "Ada"
            assert post._state.db == post.author._state.db == pg.ALIAS
            assert await tx.update(posts.filter(author__name="Ada"), content="edited") == 2
            assert await tx.all(
                posts.filter(content="edited")
                .order_by()
                .values("published")
                .annotate(n=Count("id"))
                .order_by("published")
            ) == [
                {"published": False, "n": 1},
                {"published": True, "n": 1},
            ]
        assert (await tags.aget(name="rust")).description == "Bolt's"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/commit").json() == {"ok": True}


def test_transactional_update_rolls_back_even_on_caught_database_failure(on_loop):
    api = BoltAPI()

    @api.get("/abort")
    async def abort():
        tags = Tag.objects.using(pg.ALIAS)
        rust = tags.filter(name="rust")
        with pytest.raises(RuntimeError, match="abort"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.update(rust, description="uncommitted")
                raise RuntimeError("abort")
        assert (await rust.aget()).description == ""
        with pytest.raises(TransactionManagementError, match="rolled back"):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.update(rust, description="also rolled back")
                with pytest.raises(IntegrityError):
                    await tx.update(rust, name="django")
                with pytest.raises(TransactionManagementError, match="Leave"):
                    await tx.all(tags.none())
        assert (await rust.aget()).description == ""
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/abort").json() == {"ok": True}


def test_transactional_get_holds_row_lock_until_commit(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    api = BoltAPI()

    @api.get("/lock")
    async def lock():
        tags = Tag.objects.using(pg.ALIAS)
        row_locked = asyncio.Event()
        observed_lock = asyncio.Event()

        async def first():
            async with async_orm.transaction(pg.ALIAS) as tx:
                row = await tx.get(tags.select_for_update(), name="rust")
                row_locked.set()
                await observed_lock.wait()
                assert await tx.update(tags.filter(pk=row.pk), description="first") == 1

        async def second():
            await row_locked.wait()
            async with async_orm.transaction(pg.ALIAS) as tx:
                # SKIP LOCKED omits only the locked row. A normal SELECT can still see it.
                locked = tags.select_for_update(skip_locked=True).filter(name__in=["rust", "django"])
                assert await tx.all(locked.values_list("name", flat=True)) == ["django"]
                assert (await tx.get(tags, name="rust")).description == ""
                observed_lock.set()

        async with asyncio.timeout(5):
            await asyncio.gather(first(), second())
            async with async_orm.transaction(pg.ALIAS) as tx:
                assert (await tx.get(tags.select_for_update(nowait=True), name="rust")).description == "first"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/lock").json() == {"ok": True}


def test_transactional_queries_reject_other_databases_tasks_and_unsupported_shapes(on_loop):
    api = BoltAPI()

    class CustomQuerySet(QuerySet):
        def _fetch_all(self):
            raise AssertionError("the transaction cannot bypass or run a custom fetch hook")

    @api.get("/guard")
    async def guard():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.transaction(pg.ALIAS) as tx:
            wrong = tags.using("default")
            with pytest.raises(TransactionManagementError, match="database"):
                await tx.get(wrong)
            with pytest.raises(TransactionManagementError, match="database"):
                await tx.update(wrong, description="must not write")
            with pytest.raises(TransactionManagementError, match="task"):
                await asyncio.create_task(tx.update(tags.none(), description="other task"))
            with pytest.raises(NotSupportedError):
                await tx.update(tags[:1], description="sliced")
            with pytest.raises(NotSupportedError):
                await tx.all(CustomQuerySet(model=Tag, using=pg.ALIAS))
            with pytest.raises(NotSupportedError):
                await tx.get(tags.prefetch_related("posts"), name="rust")
            with pytest.raises(NotSupportedError):
                await tx.all(tags.union(tags))
            with (
                connections[pg.ALIAS].execute_wrapper(lambda *_: pytest.fail("cannot use a synchronous wrapper")),
                pytest.raises(NotSupportedError),
            ):
                await tx.get(tags, name="rust")
            assert await tx.all(tags.none()) == []
        with pytest.raises(TransactionManagementError, match="ended"):
            await tx.all(tags.none())
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/guard").json() == {"ok": True}


def test_transactional_database_checks_follow_the_write_router(on_loop, monkeypatch):

    class SplitRouter:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            return pg.ALIAS

    monkeypatch.setattr(router, "routers", [SplitRouter()])
    api = BoltAPI()

    @api.get("/router")
    async def routed():
        tags = Tag.objects.filter(name="rust")
        async with async_orm.transaction(pg.ALIAS) as tx:
            with pytest.raises(TransactionManagementError, match="database"):
                await tx.all(tags)
            assert await tx.update(tags, description="routed") == 1
            assert (await tx.get(tags.select_for_update())).description == "routed"
            # Routing a private update clone does not redirect ordinary reads.
            assert tags.db == "default"
            assert (await tx.get(tags.using(pg.ALIAS))).description == "routed"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/router").json() == {"ok": True}
