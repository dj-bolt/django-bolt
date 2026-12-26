"""Check cached reads and empty queries on PostgreSQL."""

from __future__ import annotations

import asyncio
import threading

import django
import pytest
from asgiref.sync import sync_to_async
from django.db.models import Prefetch, QuerySet
from django.db.models.signals import post_init

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_atomic as atomic
from . import test_loop_direct as direct

on_loop = pg.on_loop
writing = atomic.writing
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


def test_first_with_cleared_ordering_matches_django_inside_atomic(writing):
    api = BoltAPI()

    @api.get("/first")
    async def first():
        authors = Author.objects.using(pg.ALIAS).order_by()
        async with async_orm.atomic(pg.ALIAS):
            rows = [author async for author in authors]
            row = await authors.afirst()
            if django.VERSION >= (6, 1):
                assert row is rows[0]
            else:
                assert row.pk == min(author.pk for author in rows)
                assert row is not rows[0]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/first")
        assert response.status_code == 200, response.text


def test_empty_bulk_ids_keep_django_validation_order_inside_atomic(writing):
    api = BoltAPI()

    @api.get("/empty")
    async def empty():
        authors = Author.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            if django.VERSION >= (6, 1):
                assert await authors.ain_bulk([], field_name="name") == {}
            else:
                with pytest.raises(ValueError, match="unique field"):
                    await authors.ain_bulk([], field_name="name")
            with pytest.raises(TypeError, match="limit"):
                await authors[:1].ain_bulk([], field_name="name")
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/empty")
        assert response.status_code == 200, response.text


def test_cached_prefetch_avoids_a_worker_call_and_keeps_overrides(on_loop, handoffs):
    api = BoltAPI()

    class CustomAuthors(QuerySet):
        def first(self):
            return "custom"

        def in_bulk(self, id_list=None, *, field_name="pk"):
            return {"custom": field_name}

    @api.get("/cached")
    async def cached():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("pk").prefetch_related("tags")
        rows = [post async for post in posts]
        handoffs.clear()
        assert await async_orm.load(posts)
        cached = await sync_to_async(list)(posts)
        assert cached[0] is rows[0]
        assert len(cached[0].tags.all()) == 2
        assert handoffs == []
        custom = CustomAuthors(model=Author, using=pg.ALIAS).order_by()
        assert [author async for author in custom]
        assert await custom.afirst() == "custom"
        assert await custom.ain_bulk([], field_name="name") == {"custom": "name"}
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cached")
        assert response.status_code == 200, response.text


def test_evaluating_complete_prefetch_skips_construction_checks_only_for_cached_rows(on_loop, handoffs):
    api = BoltAPI()
    built = []

    def observe(**kwargs):
        built.append(threading.get_ident())

    @api.get("/evaluated")
    async def evaluated():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("pk")
        cached = posts.prefetch_related(Prefetch("tags", to_attr="loaded_tags"))
        rows = [post async for post in cached]
        post_init.connect(observe, sender=BlogPost)
        try:
            handoffs.clear()
            assert (await sync_to_async(list)(cached))[0] is rows[0]
            assert (await sync_to_async(tuple)(cached))[-1] is rows[-1]
            assert await sync_to_async(len)(cached) == len(rows)
            assert await sync_to_async(bool)(cached)
            assert next(await sync_to_async(iter)(cached)) is rows[0]
            assert len(next(await sync_to_async(cached.__iter__)()).loaded_tags) == 2
            assert not handoffs and not built
            # get() clones the query and must run model signals on the worker.
            fresh = await sync_to_async(cached.get)(pk=rows[0].pk)
            assert fresh is not rows[0] and fresh.pk == rows[0].pk
            assert built and threading.get_ident() not in built
        finally:
            post_init.disconnect(observe, sender=BlogPost)
        # Django caches the base rows before it attempts the invalid prefetch.
        invalid = posts.prefetch_related(Prefetch("missing", to_attr="loaded"))
        for _ in range(2):
            with pytest.raises(AttributeError, match="Cannot find 'missing'"):
                await sync_to_async(list)(invalid)
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/evaluated")
        assert response.status_code == 200, response.text


def test_concurrent_evaluations_prefetch_each_result_set(writing, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    api = BoltAPI()

    @api.get("/concurrent")
    async def concurrent():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("pk").select_for_update()
        shared = posts.prefetch_related(Prefetch("tags", to_attr="loaded_tags"))
        locked = asyncio.Event()
        reading = asyncio.Event()

        async def sizes():
            return [len(post.loaded_tags) async for post in shared]

        async def first():
            async with async_orm.atomic(pg.ALIAS):
                await posts.aget(title="Loops")
                locked.set()
                await reading.wait()
                return await sizes()

        async def second():
            await locked.wait()
            async with async_orm.atomic(pg.ALIAS):
                # This SELECT waits for the first transaction to finish its prefetch.
                reading.set()
                return await sizes()

        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            a = group.create_task(first())
            b = group.create_task(second())
        assert a.result() == b.result() == await sizes() == [2, 1, 2]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/concurrent")
        assert response.status_code == 200, response.text
