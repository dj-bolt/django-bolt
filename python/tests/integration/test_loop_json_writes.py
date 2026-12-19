"""Check PostgreSQL JSON writes and transaction ownership through public async methods."""

from __future__ import annotations

import json
from threading import get_ident

import pytest
from django.db import NotSupportedError, connections, models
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
