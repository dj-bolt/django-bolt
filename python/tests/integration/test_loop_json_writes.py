"""Check PostgreSQL JSON writes and transaction ownership through public async methods."""

from __future__ import annotations

import json
from threading import get_ident

import pytest
from django.db import NotSupportedError, connections, models
from django.db.models.signals import post_save
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


@pytest.fixture
def records(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), isolate_apps():
        calls = []

        class Encoder(json.JSONEncoder):
            def encode(self, value):
                calls.append(get_ident())
                return super().encode(value)

        class Record(models.Model):
            payload = models.JSONField(null=True, default=dict)
            history = models.JSONField(default=list)
            metadata = models.JSONField(null=True)
            note = models.JSONField(null=True, default=None)

            class Meta:
                app_label = "loop_json_writes"

        class Custom(models.Model):
            payload = models.JSONField(encoder=Encoder)

            class Meta:
                app_label = "loop_json_writes"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Record)
            editor.create_model(Custom)
        yield Record, Custom, calls
    async_orm.configure()


def test_json_writes_use_the_active_lease_and_savepoint(records):
    record, _, _ = records
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            item = await rows.acreate(payload={"array": ["é", None, True, 9]})
            empty = await rows.acreate()
            assert empty.payload == {} and empty.history == []
            assert empty.metadata is None and empty.note is None
            assert item.history is not empty.history
            inputs = [[1, None, "ok"], "text", None, {}, False]
            batch = await rows.abulk_create([record(payload=value) for value in inputs], batch_size=3)
            assert all(obj.pk and obj._state.db == pg.ALIAS for obj in batch)
            assert [obj.payload async for obj in rows.order_by("pk")] == [item.payload, {}, *inputs]
            item.payload = {"updated": True}
            await item.asave(using=pg.ALIAS, update_fields=["payload"])
            with pytest.raises(LookupError):
                async with async_orm.atomic(pg.ALIAS):
                    await rows.acreate(payload={"inner": True})
                    assert await rows.filter(payload__inner=True).aexists()
                    raise LookupError
            assert not await rows.filter(payload__inner=True).aexists()
        assert (await rows.aget(pk=item.pk)).payload == {"updated": True}
        return {"count": await rows.acount()}

    with TestClient(api) as client:
        response = client.get("/write")
        assert response.status_code == 200, response.text
        assert response.json() == {"count": 7}


def test_json_custom_encoders_stay_on_django_worker(records):
    _, custom, calls = records
    api = BoltAPI()

    @api.get("/custom")
    async def write():
        rows = custom.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await rows.acreate(payload={"item": 0})
            with pytest.raises(NotSupportedError):
                await rows.abulk_create([custom(payload={"item": 0})])
            assert not calls
        await rows.acreate(payload={"item": 1})
        await rows.abulk_create([custom(payload={"item": 2}), custom(payload={"item": 3})])
        assert len(calls) == 3 and get_ident() not in calls
        return {"count": await rows.acount()}

    with TestClient(api) as client:
        response = client.get("/custom")
        assert response.status_code == 200, response.text
        assert response.json() == {"count": 3}


@pytest.mark.parametrize(
    ("operation", "hook"),
    [
        ("create", "pre_save"),
        ("save", "pre_save"),
        ("bulk", "pre_save"),
        ("create", "post_save"),
        ("save", "post_save"),
        ("get_or_create", "default"),
        ("update_or_create", "pre_save"),
    ],
)
def test_json_hooks_installed_by_write_router(records, operation, hook):
    record, _, _ = records
    api = BoltAPI()
    calls = []
    changes = pytest.MonkeyPatch()

    def prepare(*args, **kwargs):
        calls.append(get_ident())
        return {"prepared": True}

    class Router:
        def db_for_write(self, model, **hints):
            if model is record:
                if hook == "default":
                    changes.setitem(vars(record._meta.get_field("history")), "_get_default", prepare)
                elif hook == "pre_save":
                    changes.setitem(vars(record._meta.get_field("payload")), "pre_save", prepare)
                else:
                    post_save.connect(prepare, sender=record)
            return pg.ALIAS

    def reset():
        changes.undo()
        post_save.disconnect(prepare, sender=record)

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        item = await rows.acreate(payload={"old": True})
        values = {"new": True}

        async def perform():
            if operation == "save":
                item.payload = values
                await item.asave(update_fields=["payload"])
                return item
            if operation == "bulk":
                return (await record.objects.abulk_create([record(payload=values)]))[0]
            if operation == "get_or_create":
                return (await record.objects.aget_or_create(pk=10, defaults={"payload": values}))[0]
            if operation == "update_or_create":
                return (await record.objects.aupdate_or_create(pk=item.pk, defaults={"payload": values}))[0]
            return await record.objects.acreate(payload=values)

        async with async_orm.atomic(pg.ALIAS):
            try:
                await perform()
            except NotSupportedError:
                pass
            else:
                return {"unexpected": "write inside lease"}
            assert not calls
            assert await rows.acount() == 1
            assert (await rows.aget(pk=item.pk)).payload == {"old": True}

        # Let the router install the hook again outside the lease.
        reset()
        result = await perform()
        assert calls and get_ident() not in calls
        stored = await rows.aget(pk=result.pk)
        assert stored.payload == ({"prepared": True} if hook == "pre_save" else values)
        if hook == "default":
            assert stored.history == {"prepared": True}
        return {"count": await rows.acount()}

    try:
        with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
            response = client.get("/write")
            assert response.status_code == 200, response.text
            assert response.json() == {"count": 1 if operation in ("save", "update_or_create") else 2}
    finally:
        reset()


def test_save_uses_the_key_assigned_by_the_router(records):
    record, _, _ = records
    api = BoltAPI()
    routes = []

    class Router:
        def db_for_write(self, model, **hints):
            if model is record:
                obj = hints["instance"]
                routes.append(obj.pk)
                obj.pk = 42
            return pg.ALIAS

    @api.get("/save")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.acreate(pk=42, payload={"old": True})
        item = record(payload={"new": True})
        async with async_orm.atomic(pg.ALIAS):
            await item.asave()
        return {"pk": item.pk, "count": await rows.acount(), "value": (await rows.aget(pk=42)).payload}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        response = client.get("/save")
        assert response.status_code == 200, response.text
        assert response.json() == {"pk": 42, "count": 1, "value": {"new": True}}
        assert routes == [None]


@pytest.mark.parametrize("operation", ["create", "save"])
def test_worker_save_keeps_the_alias_selected_by_the_router(records, operation):
    record, _, _ = records
    api = BoltAPI()
    routes = []

    class Router:
        def db_for_write(self, model, **hints):
            if model is record:
                routes.append("instance" in hints)
                if len(routes) > 1:
                    return "unexpected_second_route"
            return pg.ALIAS

    def wrapper(execute, sql, params, many, context):
        return execute(sql, params, many, context)

    @api.get("/routed")
    async def write():
        with connections[pg.ALIAS].execute_wrapper(wrapper):
            if operation == "create":
                item = await record.objects.acreate(payload={"routed": True})
            else:
                item = record(payload={"routed": True})
                await item.asave()
        return (await record.objects.using(pg.ALIAS).aget(pk=item.pk)).payload

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        response = client.get("/routed")
        assert response.status_code == 200, response.text
        assert response.json() == {"routed": True}
        assert routes == [operation == "save"]
