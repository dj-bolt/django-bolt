"""Batched INSERTs share one loop transaction and mirror Django's conflict handling."""

from threading import get_ident

import django
import pytest
from django.core.exceptions import FieldDoesNotExist
from django.db import IntegrityError, NotSupportedError, connections
from django.db.backends.signals import connection_created
from django.db.models import F
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def commands(on_loop, monkeypatch):
    observed = []
    execute = async_orm._Pool._execute_on

    async def record(pool, link, wrapper, sql, params, *, rows, **kwargs):
        observed.append((link, sql.split()[0]))
        return await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)

    monkeypatch.setattr(async_orm._Pool, "_execute_on", record)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield observed
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_multiple_inserts_share_connection_and_preserve_object_order(commands, monkeypatch):
    api = BoltAPI()

    @api.get("/batches")
    async def batches():
        authors = Author.objects.using(pg.ALIAS)
        items = tuple(Author(name=f"author-{i}") for i in range(5))
        result = await authors.abulk_create(items, batch_size=2)
        assert isinstance(result, list)
        assert all(a is b for a, b in zip(items, result, strict=True))
        assert all(a.pk and a.created_at and not a._state.adding and a._state.db == pg.ALIAS for a in items)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "INSERT", "COMMIT"]
        assert all(link is commands[0][0] for link, _ in commands)
        rows = authors.filter(pk__in=[a.pk for a in items]).order_by("pk")
        assert [(a.pk, a.name) async for a in rows] == [(a.pk, a.name) for a in items]

        # Honor a smaller backend batch limit even when the caller asks for more.
        commands.clear()
        monkeypatch.setattr(connections[pg.ALIAS].ops, "bulk_batch_size", lambda _fields, _objs: 1)
        explicit = [Author(pk=500 + i, name="manual") for i in range(2)]
        await authors.abulk_create(explicit, batch_size=10)
        assert [a.pk for a in explicit] == [500, 501]
        assert all(not a._state.adding and a._state.db == pg.ALIAS for a in explicit)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "COMMIT"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/batches").json() == {"ok": True}


def test_later_insert_failure_rolls_back_earlier_batches(commands):
    api = BoltAPI()

    @api.get("/rollback")
    async def rollback():
        tags = Tag.objects.using(pg.ALIAS)
        items = [Tag(name="uncommitted"), Tag(name="rust")]
        with pytest.raises(IntegrityError):
            await tags.abulk_create(items, batch_size=1)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "ROLLBACK"]
        assert all(t.pk is None and t._state.adding and t._state.db is None for t in items)
        assert not await tags.filter(name="uncommitted").aexists()
        commands.clear()
        with pytest.raises(ValueError, match="insert"):
            await tags.abulk_create([Tag(name="unused"), Tag(name=F("name"))], batch_size=1)
        assert commands == []  # Compile the later batch before sending the first one.
        with pytest.raises(ValueError, match="positive"):
            await tags.abulk_create(items, batch_size=0)
        items = await tags.abulk_create([Tag(name="rust"), Tag(name="ignored")], batch_size=1, ignore_conflicts=True)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "COMMIT"]
        assert all(t.pk is None and t._state.adding and t._state.db is None for t in items)
        assert await tags.filter(name="ignored").aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/rollback").json() == {"ok": True}


def test_batched_insert_never_retries_after_execution(commands, monkeypatch):
    api = BoltAPI()
    execute = async_orm._Pool._execute_on

    async def lost_result(pool, link, wrapper, sql, params, *, rows, **kwargs):
        result = await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)
        if sql.startswith("INSERT"):
            raise NotSupportedError("lost result")
        return result

    monkeypatch.setattr(async_orm._Pool, "_execute_on", lost_result)

    @api.get("/once")
    async def once():
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(NotSupportedError, match="lost result"):
            await tags.abulk_create([Tag(name="first"), Tag(name="second")], batch_size=1)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "ROLLBACK"]
        assert not await tags.filter(name__in=["first", "second"]).aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/once").json() == {"ok": True}


def test_multiple_inserts_use_the_outer_atomic_lease(commands):
    api = BoltAPI()

    @api.get("/atomic")
    async def atomic():
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(ValueError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                await tags.abulk_create([Tag(name="first"), Tag(name="second")], batch_size=1)
                with pytest.raises(NotSupportedError):
                    await tags.abulk_create(iter([Tag(name="unsupported")]))
                raise ValueError("abort")
        assert [cmd for _, cmd in commands] == ["BEGIN", "SAVEPOINT", "INSERT", "INSERT", "RELEASE", "ROLLBACK"]
        assert all(link is commands[0][0] for link, _ in commands)
        assert not await tags.filter(name__in=["first", "second", "unsupported"]).aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/atomic").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_mixed_keys_and_upserts_return_django_states_in_input_order(commands):
    api = BoltAPI()

    @api.get("/upsert")
    async def upsert():
        tags = Tag.objects.using(pg.ALIAS)
        rust = await tags.aget(name="rust")
        items = [
            Tag(name="paired", description="implicit wins"),
            Tag(pk=500, name="paired", description="explicit first"),
            Tag(pk=501, name="rust", description="existing"),
            Tag(name="brand new"),
        ]
        result = await tags.abulk_create(
            items, update_conflicts=True, update_fields=["description"], unique_fields=("name",)
        )
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "COMMIT"]
        assert all(link is commands[0][0] for link, _ in commands)
        assert result is not items and all(a is b for a, b in zip(result, items, strict=True))
        assert all(not tag._state.adding and tag._state.db == pg.ALIAS for tag in items)
        assert items[0].pk == items[1].pk == 500
        assert items[2].pk == (rust.pk if django.VERSION >= (6, 1) else 501)
        assert (await tags.aget(pk=rust.pk)).description == "existing"
        assert (await tags.aget(pk=500)).description == "implicit wins"
        assert (await tags.aget(pk=items[3].pk)).name == "brand new"

        commands.clear()
        (updated,) = await tags.abulk_create(
            [Tag(pk=500, name="new name")], update_conflicts=True, update_fields=["name"], unique_fields=["pk"]
        )
        assert [cmd for _, cmd in commands] == (
            ["INSERT"] if django.VERSION >= (6, 0) else ["BEGIN", "INSERT", "COMMIT"]
        )
        assert updated.pk == 500 and (await tags.aget(pk=500)).name == "new name"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/upsert").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_ignored_conflicts_preserve_explicit_and_implicit_key_states(commands):
    api = BoltAPI()

    @api.get("/ignore")
    async def ignore():
        tags = Tag.objects.using(pg.ALIAS)
        items = [Tag(name="same"), Tag(pk=500, name="same"), Tag(pk=501, name="rust"), Tag(name="other")]
        await tags.abulk_create(items, ignore_conflicts=True)
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "COMMIT"]
        assert [tag.pk for tag in items] == [None, 500, 501, None]
        assert [tag._state.adding for tag in items] == [True, False, False, True]
        assert [tag._state.db for tag in items] == [None, pg.ALIAS, pg.ALIAS, None]
        assert (await tags.aget(name="same")).pk == 500
        assert not await tags.filter(pk=501).aexists()
        assert await tags.filter(name="other").aexists()

        commands.clear()
        (tag,) = await tags.abulk_create([Tag(name="rust")], ignore_conflicts=True)
        assert [cmd for _, cmd in commands] == ["INSERT"]
        assert tag.pk is None and tag._state.adding
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/ignore").json() == {"ok": True}


def test_invalid_conflict_options_raise_before_any_write(commands):
    api = BoltAPI()

    @api.get("/invalid")
    async def invalid():
        tags = Tag.objects.using(pg.ALIAS)
        items = [Tag(name="invalid")]
        with pytest.raises(ValueError, match="mutually exclusive"):
            await tags.abulk_create(items, ignore_conflicts=True, update_conflicts=True)
        with pytest.raises(ValueError, match="Fields that will be updated"):
            await tags.abulk_create(items, update_conflicts=True)
        with pytest.raises(ValueError, match="Unique fields"):
            await tags.abulk_create(items, update_conflicts=True, update_fields=["description"])
        with pytest.raises(ValueError, match="primary keys"):
            await tags.abulk_create(items, update_conflicts=True, update_fields=["id"], unique_fields=["name"])
        with pytest.raises(FieldDoesNotExist):
            await tags.abulk_create(items, unique_fields=["missing"])
        assert not tags._for_write and not commands
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/invalid").json() == {"ok": True}


def test_explicit_insert_is_rolled_back_when_implicit_group_fails(commands):
    api = BoltAPI()

    @api.get("/mixed")
    async def mixed():
        tags = Tag.objects.using(pg.ALIAS)
        implicit, explicit = Tag(name="rust"), Tag(pk=500, name="rolled back")
        with pytest.raises(IntegrityError):
            await tags.abulk_create([implicit, explicit])
        assert [cmd for _, cmd in commands] == ["BEGIN", "INSERT", "INSERT", "ROLLBACK"]
        assert explicit.pk == 500 and not explicit._state.adding and explicit._state.db == pg.ALIAS
        assert implicit.pk is None and implicit._state.adding and implicit._state.db is None
        assert not await tags.filter(pk=500).aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/mixed").json() == {"ok": True}


def test_timestamped_batches_recheck_hooks_when_opening_the_lease(commands, monkeypatch):
    api = BoltAPI()
    calls = []

    def prepare(instance, add):
        calls.append(get_ident())
        return instance.name.upper()

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            monkeypatch.setitem(vars(Author._meta.get_field("name")), "pre_save", prepare)

    @api.get("/late")
    async def write():
        authors = Author.objects.using(pg.ALIAS)
        # Warm the ordinary pool before the multi-batch insert opens a separate connection.
        await authors.acount()
        connection_created.connect(install)
        try:
            objects = await authors.abulk_create([Author(name="first"), Author(name="second")], batch_size=1)
        finally:
            connection_created.disconnect(install)
        rows = authors.filter(pk__in=[obj.pk for obj in objects]).order_by("pk")
        return {"loop": get_ident() in calls, "names": [obj.name async for obj in rows]}

    with TestClient(api) as client:
        response = client.get("/late")
        assert response.status_code == 200, response.text
        assert response.json() == {"loop": False, "names": ["FIRST", "SECOND"]}
        assert len(calls) == 2
