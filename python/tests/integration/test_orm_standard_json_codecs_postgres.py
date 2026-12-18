"""Exercise JSON codecs across direct binding and a worker-owned transaction."""

from __future__ import annotations

import json

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models, transaction
from django.test.utils import isolate_apps

from django_bolt import BoltAPI

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@isolate_apps()
def test_builtin_json_codec_filters_and_worker_hydration(on_loop):
    class Entry(models.Model):
        encoded = models.JSONField(encoder=json.JSONEncoder)
        decoded = models.JSONField(decoder=json.JSONDecoder)
        both = models.JSONField(encoder=json.JSONEncoder, decoder=json.JSONDecoder)

        class Meta:
            app_label = "standard_json_codecs_postgres"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    entries = Entry.objects.using(pg.ALIAS)
    data = {"key": "Text", "value": [None, True, "café"]}
    entries.create(encoded=data, decoded=data, both=data)

    @sync_to_async
    def exercise():
        with compiled_natively():
            assert entries.filter(encoded=data).values_list("encoded", flat=True).get() == data
            assert entries.filter(decoded__key="Text").get().decoded == data
            with transaction.atomic(using=pg.ALIAS):
                assert entries.filter(both__value__2="café").get().both == data
                value = models.Value(data, output_field=Entry._meta.get_field("both"))
                assert entries.annotate(v=value).values_list("v", flat=True).get() == data

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with compiled_natively():
            await exercise()
        return {"ok": True}

    check(api)
