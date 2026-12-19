"""Buffered and streaming iterators respect transaction and savepoint lifetimes."""

import asyncio

import pytest
from django.db import DataError, connections
from django.db.models.expressions import RawSQL
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


def check(handler):
    api = BoltAPI()
    api.get("/cursor")(handler)
    with TestClient(api) as client:
        response = client.get("/cursor")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}


@pytest.mark.parametrize("chunk_size", [1, 2])
def test_disabled_cursor_does_not_yield_rolled_back_rows(writes, monkeypatch, chunk_size):
    async def stream():
        monkeypatch.setitem(connections[pg.ALIAS].settings_dict, "DISABLE_SERVER_SIDE_CURSORS", True)
        tags = Tag.objects.using(pg.ALIAS).order_by("id")
        async with async_orm.atomic(pg.ALIAS) as tx:
            outer = tags.aiterator(chunk_size=chunk_size)
            assert (await anext(outer)).name == "rust"
            with pytest.raises(ValueError, match="undo"):
                async with tx.savepoint():
                    await tx.update(tags.filter(name="django"), description="uncommitted")
                    inner = tags.aiterator(chunk_size=chunk_size)
                    assert (await anext(inner)).name == "rust"
                    raise ValueError("undo")
            with pytest.raises(TransactionManagementError, match="rolled back"):
                await anext(inner)
            assert (await anext(outer)).description == ""
            await outer.aclose()
        return {"ok": True}

    check(stream)


def test_disabled_cursor_checks_lifetime_before_prefetching_next_chunk(writes, monkeypatch):
    calls = []
    load = async_orm._load_related

    async def record(queryset):
        calls.append(queryset.model)
        await load(queryset)

    monkeypatch.setattr(async_orm, "_load_related", record)

    async def stream():
        monkeypatch.setitem(connections[pg.ALIAS].settings_dict, "DISABLE_SERVER_SIDE_CURSORS", True)
        authors = Author.objects.using(pg.ALIAS).order_by("id").prefetch_related("posts")
        async with async_orm.atomic(pg.ALIAS):
            rows = authors.aiterator(chunk_size=1)
            assert (await anext(rows)).name == "Ada"
            assert len(calls) == 1
        with pytest.raises(TransactionManagementError, match="ended"):
            await anext(rows)
        assert len(calls) == 1
        return {"ok": True}

    check(stream)


@pytest.mark.parametrize("disable", [False, True])
def test_outside_buffered_row_cannot_cross_into_atomic(writes, monkeypatch, disable):
    async def stream():
        monkeypatch.setitem(connections[pg.ALIAS].settings_dict, "DISABLE_SERVER_SIDE_CURSORS", disable)
        tags = Tag.objects.using(pg.ALIAS).order_by("id")
        rows = tags.aiterator(chunk_size=2)
        assert (await anext(rows)).name == "rust"
        async with async_orm.atomic(pg.ALIAS) as tx:
            await tx.update(tags.filter(name="django"), description="inside")
            with pytest.raises(TransactionManagementError):
                await anext(rows)
        return {"ok": True}

    check(stream)


def test_fetch_error_marks_savepoint_failed_and_outer_stream_survives(writes):
    async def stream():
        tags = Tag.objects.using(pg.ALIAS).order_by("id")
        async with async_orm.atomic(pg.ALIAS) as tx:
            outer = tags.aiterator(chunk_size=1)
            assert (await anext(outer)).name == "rust"
            async with tx.savepoint():
                await tx.update(tags.filter(name="django"), description="uncommitted")
                broken = tags.annotate(ratio=RawSQL("1 / (length(name) - 6)", ())).aiterator(chunk_size=1)
                with pytest.raises(DataError):
                    async for _ in broken:
                        pass
                with pytest.raises(TransactionManagementError, match="Leave"):
                    await tx.fetch("SELECT 1")
            assert (await anext(outer)).description == ""
            await outer.aclose()
            assert await tx.fetch("SELECT 1") == [(1,)]
        return {"ok": True}

    check(stream)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_cancel_during_fetch_discards_lease_and_rolls_back(writes, monkeypatch):
    execute = async_orm._Pool._execute_on

    async def stream():
        fetching = asyncio.Event()
        tags = Tag.objects.using(pg.ALIAS).filter(name="rust")

        async def observe(pool, link, wrapper, sql, params, **kwargs):
            if sql.startswith("FETCH FORWARD"):
                fetching.set()
            return await execute(pool, link, wrapper, sql, params, **kwargs)

        monkeypatch.setattr(async_orm._Pool, "_execute_on", observe)

        async def reader():
            async with async_orm.atomic(pg.ALIAS) as tx:
                await tx.update(tags, description="cancelled")
                rows = tags.annotate(wait=RawSQL("pg_sleep(1)", ())).aiterator(chunk_size=1)
                await anext(rows)

        async with asyncio.timeout(5):
            child = asyncio.create_task(reader())
            await fetching.wait()
            child.cancel()
            with pytest.raises(asyncio.CancelledError):
                await child
            # With the transaction pool capped at one slot this needs a new lease.
            async with async_orm.atomic(pg.ALIAS) as tx:
                assert (await tx.get(tags)).description == ""
                assert await tx.update(tags, description="replacement") == 1
        return {"ok": True}

    check(stream)
