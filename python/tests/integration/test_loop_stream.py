"""Non-holdable PostgreSQL cursors on an atomic block's existing connection."""

import asyncio

import pytest
from django.db import connections
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def commands(on_loop, monkeypatch):
    seen = []
    execute = async_orm._Pool._execute_on

    async def record(pool, link, wrapper, sql, params, *, rows):
        seen.append((link, sql))
        return await execute(pool, link, wrapper, sql, params, rows=rows)

    monkeypatch.setattr(async_orm._Pool, "_execute_on", record)
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "1")
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield seen
    async_orm.configure()


def check(route):
    api = BoltAPI()
    api.get("/stream")(route)
    with TestClient(api) as client:
        response = client.get("/stream")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_on_demand_fetch_and_one_lease_with_prefetch(commands):
    async def stream():
        tags = Tag.objects.using(pg.ALIAS).order_by("id").filter(name__startswith="unused-")
        async with async_orm.atomic(pg.ALIAS):
            rows = tags.select_for_update().values_list("name", flat=True).aiterator(chunk_size=2)
            assert await anext(rows) == "unused-0"
            assert "WITHOUT HOLD" in commands[1][1] and "FOR UPDATE" in commands[1][1]
            assert len(commands) == 3 and commands[2][1].startswith("FETCH FORWARD 2 ")
            assert await anext(rows) == "unused-1"
            assert len(commands) == 3
            assert await anext(rows) == "unused-2"
            assert commands[3][1] == commands[2][1]
            authors = Author.objects.using(pg.ALIAS).prefetch_related("posts")
            related = [len(a.posts.all()) async for a in authors.aiterator(chunk_size=1)]
            assert sum(related) == 3
            await rows.aclose()
            assert len({link for link, sql in commands}) == 1
            assert len({sql for _, sql in commands if sql.startswith("CLOSE ")}) == 2
            assert not [i async for i in tags.none().aiterator()]
            assert len([i async for i in tags.aiterator(chunk_size=3)]) == 25
        return {"ok": True}

    check(stream)


def test_savepoint_rollback_invalidates_only_new_portals(commands):
    async def stream():
        qs = Tag.objects.using(pg.ALIAS).order_by("id")
        async with async_orm.atomic(pg.ALIAS):
            outer = qs.aiterator(chunk_size=1)
            assert (await anext(outer)).name == "rust"
            with pytest.raises(ValueError, match="undo"):
                async with async_orm.atomic(pg.ALIAS):
                    inner = qs.aiterator(chunk_size=2)
                    await anext(inner)
                    raise ValueError("undo")
            with pytest.raises(TransactionManagementError, match="rolled back"):
                await anext(inner)
            assert (await anext(outer)).name == "django"
            await outer.aclose()
            assert len([sql for _, sql in commands if sql.startswith("CLOSE ")]) == 1
        return {"ok": True}

    check(stream)


@pytest.mark.parametrize("disable", [False, True])
def test_partial_chunks_do_not_escape_the_transaction_or_task(commands, disable, monkeypatch):
    async def stream():
        monkeypatch.setitem(connections[pg.ALIAS].settings_dict, "DISABLE_SERVER_SIDE_CURSORS", disable)
        qs = Tag.objects.using(pg.ALIAS).order_by("id")
        async with async_orm.atomic(pg.ALIAS):
            child = qs.aiterator(chunk_size=2)
            await anext(child)
            with pytest.raises(TransactionManagementError, match="task"):
                await asyncio.create_task(anext(child))
            rows = qs.aiterator(chunk_size=2)
            await anext(rows)
        with pytest.raises(TransactionManagementError, match="ended"):
            await anext(rows)
        assert any(sql.startswith("DECLARE") for _, sql in commands) is (not disable)
        return {"ok": True}

    check(stream)


def test_outside_cursor_cannot_fetch_from_a_second_connection_inside_atomic(commands):
    async def stream():
        rows = Tag.objects.using(pg.ALIAS).order_by("id").aiterator(chunk_size=1)
        assert (await anext(rows)).name == "rust"
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(TransactionManagementError, match="outside cursor"):
                await anext(rows)
            assert await Tag.objects.using(pg.ALIAS).aexists()
        return {"ok": True}

    check(stream)
