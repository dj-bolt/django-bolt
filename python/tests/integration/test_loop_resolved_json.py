"""Render jsonb paths on the loop while Django handles custom codecs."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.models import F
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_resolved
from django_bolt.testing import TestClient
from tests.integration import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True),
]


@isolate_apps()
def test_json_default_projection_keeps_codecs_on_worker(on_loop, monkeypatch):
    encodes = []
    decodes = []

    class Encoder(json.JSONEncoder):
        def encode(self, value):
            encodes.append(threading.get_ident())
            return super().encode(value)

    class Decoder(json.JSONDecoder):
        def decode(self, value, **kwargs):
            decodes.append(threading.get_ident())
            return super().decode(value, **kwargs)

    class Entry(models.Model):
        payload = models.JSONField()
        custom = models.JSONField(encoder=Encoder, decoder=Decoder)

        class Meta:
            app_label = "loop_resolved_json"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    entries = Entry.objects.using(pg.ALIAS)
    entries.create(payload={"path": [{"123": "item"}]}, custom={"value": 1})
    entries.create(payload={"path": [{"123": "other"}]}, custom={"value": 2})
    encodes.clear()
    decodes.clear()
    rendered = []
    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        statement = compile_statement(compiler, **kwargs)
        if statement is not None and compiler.query.model is Entry:
            rendered.append(asyncio.get_running_loop())
        return statement

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def read():
        worker = threading.get_ident()
        matches = entries.filter(
            payload__has_key=F("payload__path__0__123"),
            payload__path__0__123__iexact="ITEM",
        )
        assert [entry.custom for entry in matches] == [{"value": 1}]
        assert decodes == [worker]
        assert not encodes
        assert [entry.custom for entry in entries.filter(custom={"value": 2})] == [{"value": 2}]
        assert decodes == [worker, worker]
        assert encodes == [worker]

    api = BoltAPI()

    @api.get("/read")
    async def endpoint():
        await read()
        assert rendered == [asyncio.get_running_loop()]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/read")
        assert response.status_code == 200, response.text
