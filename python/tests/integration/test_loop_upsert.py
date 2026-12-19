"""Concurrent PostgreSQL lookup/create and locked update/create on a Bolt worker."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import uuid4

import pytest
from django.db import IntegrityError, NotSupportedError, OperationalError, models
from django.db.backends.signals import connection_created
from django.db.models.signals import post_save
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_save

on_loop = pg.on_loop
saved_label = test_loop_save.saved_label
pytestmark = pytest.mark.postgres


@pytest.fixture
def statements(on_loop, monkeypatch):
    sent = []
    execute = async_orm._Pool._execute_on

    async def record(pool, link, wrapper, sql, params, *, rows):
        sent.append(sql)
        return await execute(pool, link, wrapper, sql, params, rows=rows)

    monkeypatch.setattr(async_orm._Pool, "_execute_on", record)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield sent
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_lookup_then_create_and_locked_update_with_distinct_defaults(statements):
    api = BoltAPI()

    @api.get("/create")
    async def create():
        tags = Tag.objects.using(pg.ALIAS)
        tag, created = await tags.aget_or_create(name="new", defaults={"description": "a"})
        assert tags._for_write and created and tag.pk and tag.description == "a"
        assert tag._state.db == pg.ALIAS and not tag._state.adding
        same, created = await tags.aget_or_create(name="new", defaults={"description": "b"})
        assert not created and same == tag and same.description == "a"
        assert [s.split()[0] for s in statements] == ["BEGIN", "INSERT", "COMMIT"]
        statements.clear()
        params = {"name": "other", "defaults": {"description": "later"}, "create_defaults": {"description": "first"}}
        first, created = await tags.aupdate_or_create(**params)
        assert created and first.description == "first"
        second, created = await tags.aupdate_or_create(**params)
        assert not created and second == first and second.description == "later"
        assert (await tags.aget(pk=first.pk)).description == "later"
        assert sum("FOR UPDATE" in sql for sql in statements) == 2
        assert sum(sql.startswith("INSERT") for sql in statements) == 1
        assert sum(sql.startswith("UPDATE") for sql in statements) == 1
        assert statements[-1] == "COMMIT"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/create").json() == {"ok": True}


def test_locked_update_preserves_auto_now_and_django_errors(statements):
    api = BoltAPI()

    @api.get("/save")
    async def save():
        posts = BlogPost.objects.using(pg.ALIAS)
        before = await posts.aget(title="Loops")
        obj, created = await posts.aupdate_or_create(pk=before.pk, defaults={"published": True})
        assert not created and obj.published and obj.updated_at > before.updated_at
        stored = await posts.aget(pk=obj.pk)
        assert stored.updated_at == obj.updated_at and stored.created_at == before.created_at
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(Tag.MultipleObjectsReturned):
            await tags.aupdate_or_create(description="")
        with pytest.raises(IntegrityError):
            await tags.aupdate_or_create(name="missing", create_defaults={"name": "rust"})
        assert not await tags.filter(name="missing").aexists()
        assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in statements)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/save").json() == {"ok": True}


@pytest.mark.parametrize("locked", [False, True])
def test_concurrent_insert_loser_fetches_winner_without_replaying(statements, monkeypatch, locked):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "3")
    api = BoltAPI()
    execute = async_orm._Pool._execute_on
    tags = Tag.objects.using(pg.ALIAS)
    last_pk = tags.latest("pk").pk

    @api.get("/race")
    async def race():
        ready = asyncio.Event()
        attempts = 0

        async def synchronize(pool, link, wrapper, sql, params, *, rows):
            nonlocal attempts
            if sql.startswith("INSERT"):
                attempts += 1
                if attempts == 2:
                    ready.set()
                await ready.wait()
            return await execute(pool, link, wrapper, sql, params, rows=rows)

        monkeypatch.setattr(async_orm._Pool, "_execute_on", synchronize)

        async def contender(value):
            qs = Tag.objects.using(pg.ALIAS)
            write = qs.aupdate_or_create if locked else qs.aget_or_create
            return await write(name="race", defaults={"description": value})

        results = await asyncio.wait_for(asyncio.gather(contender("first"), contender("second")), timeout=10)
        assert attempts == 2 and sum(created for _, created in results) == 1
        assert results[0][0].pk == results[1][0].pk
        stored = await Tag.objects.using(pg.ALIAS).aget(name="race")
        if locked:
            assert sum("FOR UPDATE" in s for s in statements) == 3
            assert sum(s.startswith("UPDATE") for s in statements) == 1
            assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in statements)
            assert stored.description == next(obj.description for obj, created in results if not created)
        else:
            assert stored.description == results[0][0].description == results[1][0].description
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/race").json() == {"ok": True}
    assert tags.filter(name="race").count() == 1
    # PostgreSQL consumes a sequence value even when the losing insert rolls back.
    assert tags.create(name="after race").pk == last_pk + 3


def test_upsert_fallback_for_callable_defaults_and_signals(statements):
    api = BoltAPI()
    calls = []

    def receiver(**kwargs):
        calls.append(kwargs["created"])

    @api.get("/fallback")
    async def fallback():
        tags = Tag.objects.using(pg.ALIAS)
        computed = {"description": lambda: tags.get(name="rust").name}
        obj, created = await tags.aget_or_create(name="computed", defaults=computed)
        assert created and obj.description == "rust"
        post_save.connect(receiver, sender=Tag)
        try:
            refreshed, created = await tags.aupdate_or_create(name="computed", defaults={"description": "updated"})
            assert not created and refreshed.description == "updated" and calls == [False]
        finally:
            post_save.disconnect(receiver, sender=Tag)
        assert not statements
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/fallback").json() == {"ok": True}


@pytest.mark.parametrize("locked", [False, True])
def test_upsert_rechecks_non_callable_values_after_routing(statements, locked):
    api = BoltAPI()
    calls = []
    defaults = {"name": "initial"}

    class QueryingName:
        def __str__(self):
            calls.append("converted")
            return Tag.objects.using(pg.ALIAS).get(name="rust").name

    class Router:
        def db_for_write(self, model, **hints):
            # A router runs after the initial eligibility check, before the lookup.
            defaults["name"] = QueryingName()
            return pg.ALIAS

    @api.get("/binding")
    async def binding():
        write = Author.objects.aupdate_or_create if locked else Author.objects.aget_or_create
        authors = Author.objects.using(pg.ALIAS)
        defaults["name"] = "initial"
        obj, created = await write(email="bolt@example.com", defaults=defaults)
        assert created and obj.pk == reference.pk + 1
        assert (await authors.aget(pk=obj.pk)).name == expected
        assert calls == ["converted"]
        defaults["name"] = "initial"
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await write(email="atomic@example.com", defaults=defaults)
        assert calls == ["converted"]
        assert not await authors.filter(email="atomic@example.com").aexists()
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        write = Author.objects.update_or_create if locked else Author.objects.get_or_create
        reference, created = write(email="django@example.com", defaults=defaults)
        expected = Author.objects.using(pg.ALIAS).get(pk=reference.pk).name
        assert created and expected == "rust" and calls == ["converted"]
        calls.clear()
        with TestClient(api) as client:
            assert client.get("/binding").json() == {"ok": True}
    assert Author.objects.using(pg.ALIAS).filter(email="bolt@example.com").count() == 1


@pytest.mark.parametrize(
    ("locked", "name", "new"), [(False, "late", True), (True, "late", True), (True, "rust", False)]
)
def test_upsert_honors_save_receiver_connected_while_opening_the_lease(statements, locked, name, new):
    api = BoltAPI()
    events = []
    connections_opened = 0

    def receiver(sender, instance, using, created, **kwargs):
        events.append((created, sender.objects.using(using).get(pk=instance.pk).name))

    def install(connection, **kwargs):
        nonlocal connections_opened
        if connection.alias == pg.ALIAS:
            connections_opened += 1
            # The worker prepares its read pool first, then opens the private transaction.
            if connections_opened == 2:
                post_save.connect(receiver, sender=Tag)

    @api.get("/signal")
    async def signal():
        tags = Tag.objects.using(pg.ALIAS)
        write = tags.aupdate_or_create if locked else tags.aget_or_create
        connection_created.connect(install)
        try:
            obj, created = await write(name=name, defaults={"description": "saved"})
            assert created is new and obj.description == "saved"
            assert events == [(new, name)]
        finally:
            connection_created.disconnect(install)
            post_save.disconnect(receiver, sender=Tag)
        if locked:
            assert not any("FOR UPDATE" in sql for sql in statements)
        assert await tags.filter(name=name).acount() == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/signal").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_upsert_uses_write_router_and_never_replays_uncertain_commit(statements, monkeypatch):
    class Router:
        def db_for_write(self, model, **hints):
            return pg.ALIAS

    api = BoltAPI()
    execute = async_orm._Pool._execute_on

    async def lose_commit(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql == "COMMIT":
            raise OperationalError("lost commit")
        return result

    monkeypatch.setattr(async_orm._Pool, "_execute_on", lose_commit)

    @api.get("/lost")
    async def lost():
        with pytest.raises(OperationalError, match="lost commit"):
            await Author.objects.aupdate_or_create(
                name="uncertain", defaults={"bio": "updated"}, create_defaults={"bio": "created"}
            )
        # A replay can update the committed row without a second INSERT.
        authors = Author.objects.using(pg.ALIAS).filter(name="uncertain")
        assert await authors.acount() == 1
        assert (await authors.aget()).bio == "created"
        assert sum(s.startswith("INSERT") for s in statements) == 1
        assert not any(s.startswith("UPDATE") for s in statements)
        assert statements.count("COMMIT") == 1
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        assert client.get("/lost").json() == {"ok": True}


def test_upsert_atomic_savepoints_and_rollback(statements):
    api = BoltAPI()

    @api.get("/atomic")
    async def atomic():
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(RuntimeError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                obj, created = await tags.aget_or_create(name="inside")
                assert created
                with pytest.raises(IntegrityError):
                    await tags.aupdate_or_create(name="missing", create_defaults={"name": "rust"})
                obj, created = await tags.aupdate_or_create(pk=obj.pk, defaults={"name": "changed"})
                assert not created and obj.name == "changed"
                with pytest.raises(NotSupportedError):
                    await tags.aget_or_create(name="unsafe", defaults={"description": lambda: "no"})
                raise RuntimeError("abort")
        assert not await tags.filter(name__in=["inside", "changed", "unsafe"]).aexists()
        assert statements.count("BEGIN") == statements.count("ROLLBACK") == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/atomic").json() == {"ok": True}


def test_upsert_on_helper_queryset_preserves_filters_and_factory_defaults(statements, saved_label):
    api = BoltAPI()

    @api.get("/helpers")
    async def helpers():
        labels = saved_label.labels.using(pg.ALIAS)
        before = date.today()
        first, created = await labels.aget_or_create(name="first", defaults={"created": date.today})
        assert created and before <= first.created <= date.today()
        filtered = labels.named("first")
        updated, created = await filtered.aupdate_or_create(pk=first.pk, defaults={"token": uuid4})
        assert not created and updated.token != first.token
        assert (await filtered.aget()).token == updated.token
        with pytest.raises(IntegrityError):
            await labels.named("excluded").aupdate_or_create(name="first", defaults={"token": uuid4})
        async with async_orm.atomic(pg.ALIAS):
            second, created = await labels.aupdate_or_create(name="second")
            assert created and second.pk != first.pk
            assert await labels.named("second").aget_or_create(name="second") == (second, False)
        assert sum(s.startswith("INSERT") for s in statements) == 3
        assert sum(s.startswith("UPDATE") for s in statements) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/helpers").json() == {"ok": True}


def test_upsert_never_bypasses_overridden_queryset_methods(statements):
    api = BoltAPI()

    class CustomQuerySet(models.QuerySet):
        def get(self, *args, **kwargs):
            return super().get(name="rust")

    @api.get("/overrides")
    async def overrides():
        qs = CustomQuerySet(model=Tag, using=pg.ALIAS)
        obj, created = await qs.aget_or_create(name="ignored")
        assert not created and obj.name == "rust"
        obj, created = await qs.aupdate_or_create(name="ignored", defaults={"description": "changed"})
        assert not created and obj.name == "rust" and obj.description == "changed"
        assert not statements
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await qs.aupdate_or_create(name="ignored")
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/overrides").json() == {"ok": True}
