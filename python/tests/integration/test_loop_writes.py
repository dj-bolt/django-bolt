"""The optional loop write path uses one PostgreSQL statement and never retries it."""

from __future__ import annotations

import asyncio

import django
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, OperationalError, connections, models
from django.db.backends.utils import CursorWrapper
from django.db.models.functions import Concat
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop, monkeypatch):
    sent = []
    command = async_orm._Pool.command
    insert = async_orm._Pool.insert

    async def record_command(pool, wrapper, sql, params):
        sent.append(sql)
        return await command(pool, wrapper, sql, params)

    async def record_insert(pool, wrapper, sql, params):
        sent.append(sql)
        return await insert(pool, wrapper, sql, params)

    monkeypatch.setattr(async_orm._Pool, "command", record_command)
    monkeypatch.setattr(async_orm._Pool, "insert", record_insert)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield sent
    async_orm.configure()


@pytest.fixture
def bulk_writes(on_loop, monkeypatch):
    sent = []
    execute = CursorWrapper.execute

    def record(cursor, sql, params=None):
        # Include statements on a transaction lease, and exclude sync fallbacks.
        if (
            cursor.db.alias == pg.ALIAS
            and asyncio._get_running_loop() is not None
            and sql.startswith(("INSERT", "UPDATE"))
        ):
            sent.append(sql)
        return execute(cursor, sql, params)

    monkeypatch.setattr(CursorWrapper, "execute", record)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield sent
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_loop_update_rowcount_expressions_and_errors(writes):
    api = BoltAPI()

    @api.get("/update")
    async def update():
        posts = BlogPost.objects.using(pg.ALIAS).filter(author__name="Ada")
        assert len([p async for p in posts]) == 2
        assert await posts.aupdate(title=Concat("title", models.Value(" %'")), published=False) == 2
        assert posts._for_write and posts._result_cache is None
        assert sorted([p.title async for p in posts]) == ["Lanes %'", "Loops %'"]
        assert await posts.filter(title="no such title").aupdate(published=True) == 0
        assert await posts.none().aupdate(published=True) == 0
        assert await posts.aupdate() == 0
        with pytest.raises(IntegrityError):
            await Tag.objects.using(pg.ALIAS).aupdate(name="conflict")
        assert await posts.aupdate(published=True) == 2
        assert len(writes) == 4 and all(s.startswith("UPDATE ") for s in writes)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/update").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_loop_bulk_create_returning_and_atomicity(bulk_writes):
    api = BoltAPI()

    @api.get("/insert")
    async def insert():
        qs = Author.objects.using(pg.ALIAS)
        objs = [Author(name="Dave"), Author(name="Eva")]
        created = await qs.abulk_create(objs)
        assert created is not objs
        assert all(a is b for a, b in zip(objs, created, strict=True))
        assert all(a.pk and a.created_at and not a._state.adding and a._state.db == pg.ALIAS for a in objs)
        assert [a.name async for a in qs.filter(pk__in=[a.pk for a in objs]).order_by("pk")] == ["Dave", "Eva"]
        explicit = Author(pk=584, name="Manual")
        await qs.abulk_create([explicit])
        assert explicit.pk == 584 and not explicit._state.adding
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(IntegrityError):
            await tags.abulk_create([Tag(name="new"), Tag(name="rust")])
        assert not await tags.filter(name="new").aexists()
        assert len(bulk_writes) == 3 and all("RETURNING" in s for s in bulk_writes)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/insert").json() == {"ok": True}


def test_loop_writes_keep_complex_writes_on_thread(writes):
    api = BoltAPI()

    class CustomQuerySet(models.QuerySet):
        def update(self, **kwargs):
            return 44

    @api.get("/fallback")
    async def fallback():
        qs = Tag.objects.using(pg.ALIAS)
        with pytest.raises(TypeError, match="slice"):
            await qs[:1].aupdate(name="first")
        with pytest.raises(IntegrityError):
            await qs.abulk_create([Tag(name="other"), Tag(name="rust")], batch_size=1)
        assert not await qs.filter(name="other").aexists()
        assert await CustomQuerySet(model=Tag, using=pg.ALIAS).aupdate(name="other") == 44
        with connections[pg.ALIAS].execute_wrapper(
            lambda execute, sql, params, many, ctx: execute(sql, params, many, ctx)
        ):
            explicit, implicit = await qs.abulk_create([Tag(pk=500, name="explicit"), Tag(name="implicit")])
            assert explicit.pk == 500 and implicit.pk
            (ignored,) = await qs.abulk_create([Tag(name="rust")], ignore_conflicts=True)
            assert ignored.pk is None and ignored._state.adding
            assert await qs.filter(name="django").aupdate(name="renamed") == 1
        assert writes == []
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/fallback").json() == {"ok": True}


def test_loop_update_does_not_replay_after_transport_error(writes, monkeypatch):
    api = BoltAPI()
    command = async_orm._Pool.command

    async def drop_result(pool, wrapper, sql, params):
        await command(pool, wrapper, sql, params)
        raise OperationalError("lost result")

    monkeypatch.setattr(async_orm._Pool, "command", drop_result)

    @api.get("/once")
    async def once():
        qs = Tag.objects.using(pg.ALIAS).filter(name="rust")
        with pytest.raises(OperationalError, match="lost result"):
            await qs.aupdate(description=Concat("description", models.Value("!")))
        assert (await qs.aget()).description == "!"
        assert len(writes) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/once").json() == {"ok": True}


def test_loop_writes_require_opt_in(on_loop):
    methods = (
        (models.Model, "asave"),
        (models.QuerySet, "acreate"),
        (models.QuerySet, "aupdate"),
        (models.QuerySet, "abulk_create"),
        (models.QuerySet, "abulk_update"),
    )
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
        async_orm.configure()
        originals = [getattr(cls, name) for cls, name in methods]
        assert all(fn.__module__.startswith("django.db.") for fn in originals)
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            for _ in range(2):
                async_orm.configure()
                assert all(getattr(cls, name).__module__.startswith("django_bolt.") for cls, name in methods)
        async_orm.configure()
        assert [getattr(cls, name) for cls, name in methods] == originals
    with (
        override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True, BOLT_ASYNC_ORM_ON_LOOP=False),
        pytest.raises(ImproperlyConfigured, match="requires"),
    ):
        async_orm.configure()


def test_write_router_uses_primary_for_update_and_insert(bulk_writes):
    class Router:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            return pg.ALIAS

    api = BoltAPI()

    @api.get("/router")
    async def route():
        qs = Tag.objects.all()
        tag = Tag(name="routed")
        await qs.abulk_create([tag])
        assert tag._state.db == pg.ALIAS and qs._for_write
        assert await Tag.objects.filter(pk=tag.pk).aupdate(name="updated") == 1
        assert len(bulk_writes) == 2
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        assert client.get("/router").json() == {"ok": True}
    assert Tag.objects.using(pg.ALIAS).filter(name="updated").exists()


def test_write_fallback_before_send_and_custom_pre_save(writes, monkeypatch):
    api = BoltAPI()
    field = Tag._meta.get_field("name")
    original = field.pre_save

    @api.get("/fallback")
    async def fallback():
        qs = Tag.objects.using(pg.ALIAS)
        with monkeypatch.context() as patch:
            patch.setattr(field, "pre_save", lambda obj, add: original(obj, add).upper())
            await qs.abulk_create([Tag(name="custom")])
        assert await qs.filter(name="CUSTOM").aexists()
        # Django 5.2 wraps even a single bulk insert in transaction.atomic().
        assert [sql.split()[0] for sql in writes] == (["INSERT"] if django.VERSION >= (6, 0) else [])

        async def unavailable(*_args):
            return None

        monkeypatch.setattr(async_orm._Pool, "command", unavailable)
        monkeypatch.setattr(async_orm._Pool, "insert", unavailable)
        await qs.abulk_create([Tag(name="before")])
        assert await qs.filter(name="before").aupdate(name="after") == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/fallback").json() == {"ok": True}


def test_loop_insert_does_not_replay_after_transport_error(bulk_writes, monkeypatch):
    api = BoltAPI()
    execute = async_orm._Pool._execute_on
    # Django 5.2 commits after processing the returned keys.
    last_statement = "INSERT" if django.VERSION >= (6, 0) else "COMMIT"

    async def drop_result(pool, link, wrapper, sql, params, **kwargs):
        result = await execute(pool, link, wrapper, sql, params, **kwargs)
        if sql.startswith(last_statement):
            raise OperationalError("lost result")
        return result

    monkeypatch.setattr(async_orm._Pool, "_execute_on", drop_result)

    @api.get("/once")
    async def once():
        qs = Author.objects.using(pg.ALIAS)
        with pytest.raises(OperationalError, match="lost result"):
            await qs.abulk_create([Author(name="Once")])
        assert await qs.filter(name="Once").acount() == 1
        assert len(bulk_writes) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/once").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_concurrent_loop_saves_recover_after_single_unique_violation(writes, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "4")
    api = BoltAPI()

    @api.get("/mixed")
    async def mixed():
        qs = Tag.objects.using(pg.ALIAS)

        async def change(i):
            if i == 5:
                with pytest.raises(IntegrityError):
                    await qs.acreate(name="rust")
                return
            item = await qs.acreate(name=f"parallel-{i}")
            item.description = f"changed-{i}"
            await item.asave(update_fields=["description"])
            assert (await qs.aget(pk=item.pk)).description == item.description

        await asyncio.gather(*(change(i) for i in range(20)))
        assert len(writes) == 39
        rows = [row async for row in qs.filter(name__startswith="parallel-")]
        assert len(rows) == 19
        for row in rows:
            row.description = "done"
        assert await qs.abulk_update(rows, ["description"]) == 19
        assert len(writes) == 40
        assert await qs.filter(description="done").acount() == 19
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/mixed").json() == {"ok": True}
