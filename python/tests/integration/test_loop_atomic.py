"""Ordinary ORM methods must stay on their leased connection until the block ends."""

import asyncio

import pytest
from asgiref.sync import sync_to_async
from django.db import IntegrityError, NotSupportedError
from django.db.models import Count, QuerySet
from django.db.models.signals import post_delete
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writing(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_atomic_ordinary_queries_use_one_connection_and_rollback(writing, monkeypatch):
    api = BoltAPI()
    links = set()
    execute = async_orm._Pool._execute_on

    async def trace(pool, link, *args, **kwargs):
        links.add(link)
        return await execute(pool, link, *args, **kwargs)

    monkeypatch.setattr(async_orm._Pool, "_execute_on", trace)

    @api.get("/atomic")
    async def route():
        tags = Tag.objects.using(pg.ALIAS)
        new = tags.filter(name__startswith="atomic-")
        with pytest.raises(ValueError, match="undo"):
            async with async_orm.atomic(pg.ALIAS) as tx:
                obj = await tags.acreate(name="atomic-a")
                obj.description = "first"
                await obj.asave(update_fields=["description"])
                await tags.abulk_create([Tag(name="atomic-b"), Tag(name="atomic-c")], batch_size=1)
                assert (await new.select_for_update().aget(pk=obj.pk)).description == "first"
                assert await new.acount() == 3
                assert await new.acontains(obj)
                assert await new.aaggregate(n=Count("id")) == {"n": 3}
                assert (await new.order_by("name").afirst()).pk == obj.pk
                rows = [t async for t in new.order_by("name").aiterator(chunk_size=2)]
                assert [r.name for r in rows] == ["atomic-a", "atomic-b", "atomic-c"]
                for row in rows:
                    row.description = "batch"
                assert await tags.abulk_update(rows, ["description"], batch_size=1) == 3
                assert await new.filter(description="batch").acount() == 3
                assert await new.aupdate(description="edited") == 3
                assert (await tx.get(tags, pk=obj.pk)).description == "edited"
                assert await tx.fetch(f'SELECT name FROM "{Tag._meta.db_table}" WHERE id = %s', [obj.pk]) == [
                    ("atomic-a",)
                ]
                assert len(links) == 1
                raise ValueError("undo")
        assert not await new.aexists()
        async with async_orm.atomic(pg.ALIAS):
            obj, created = await tags.aget_or_create(name="atomic-created")
            assert created
            changed, created = await tags.aupdate_or_create(name=obj.name, defaults={"description": "done"})
            assert not created and changed.pk == obj.pk
        assert (await new.aget()).description == "done"
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/atomic")
        assert response.status_code == 200, response.text
    assert Tag.objects.using(pg.ALIAS).filter(description="done").count() == 1


def test_atomic_nested_rollback_and_relation_prefetch(writing):
    api = BoltAPI()

    @api.get("/nested")
    async def route():
        authors = Author.objects.using(pg.ALIAS)
        posts = BlogPost.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            author = await authors.acreate(name="pending")
            await posts.acreate(author=author, title="new")
            with pytest.raises(IntegrityError):
                async with async_orm.atomic(pg.ALIAS):
                    await posts.filter(author=author).aupdate(title="wrong")
                    await Tag.objects.using(pg.ALIAS).acreate(name="rust")
            result = await authors.prefetch_related("posts").aget(pk=author.pk)
            assert [post.title for post in result.posts.all()] == ["new"]
        assert (await posts.aget(author=author)).title == "new"
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/nested")
        assert response.status_code == 200, response.text


def test_atomic_rejects_cross_task_cross_database_and_thread_sql(writing):
    api = BoltAPI()

    class CustomQuerySet(QuerySet):
        def update(self, **kwargs):
            raise AssertionError("must never be reached")

    @api.get("/reject")
    async def route():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(TransactionManagementError):
                await asyncio.create_task(tags.acreate(name="child"))
            with pytest.raises(TransactionManagementError):
                await tags.using("default").aexists()

            def receiver(**kwargs):
                raise AssertionError("must never dispatch a delete signal on another connection")

            post_delete.connect(receiver, sender=Tag)
            try:
                with pytest.raises(NotSupportedError):
                    await tags.filter(name="rust").adelete()
            finally:
                post_delete.disconnect(receiver, sender=Tag)
            with pytest.raises(NotSupportedError):
                await CustomQuerySet(model=Tag, using=pg.ALIAS).aupdate(name="escaped")
            with pytest.raises(NotSupportedError):
                await sync_to_async(tags.create)(name="escaped")
            assert await sync_to_async(str)(123) == "123"
            assert await tags.filter(name="rust").aexists()
        assert not await tags.filter(name__in=["child", "escaped"]).aexists()
        # The normal ORM executor must be usable again after leaving the block.
        assert await sync_to_async(tags.exists)()
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/reject")
        assert response.status_code == 200, response.text
