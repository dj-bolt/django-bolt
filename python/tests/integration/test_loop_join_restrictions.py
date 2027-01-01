"""SQL hooks on virtual relations share the session of the final PostgreSQL query."""

from __future__ import annotations

import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.backends.utils import CursorWrapper
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_resolved, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@isolate_apps("tests")
def test_related_hooks_and_exact_statement_run_once_on_the_same_worker(on_loop, monkeypatch):
    events = []
    compiled = []
    sent = []
    executed = []

    class Language:
        def __init__(self, alias):
            self.alias = alias

        def as_postgresql(self, compiler, connection):
            assert asyncio._get_running_loop() is None
            assert connection is connections[pg.ALIAS]
            with connection.cursor() as cursor:
                cursor.execute("SELECT 7")
                events.append(("sql", threading.get_ident(), cursor.fetchone()[0]))
            return f'{connection.ops.quote_name(self.alias)}."language" = %s', ("en",)

    class EnglishCaption(models.ForeignObject):
        requires_unique_target = False

        def get_extra_restriction(self, alias, related_alias):
            assert asyncio._get_running_loop() is None
            events.append(("resolve", threading.get_ident()))
            return Language(alias)

    class Photo(models.Model):
        title = models.TextField()
        caption = EnglishCaption(
            "Caption",
            from_fields=("id",),
            to_fields=("photo",),
            related_name="+",
            on_delete=models.CASCADE,
            null=True,
        )

        class Meta:
            app_label = "tests"

    class Caption(models.Model):
        photo = models.ForeignKey(Photo, on_delete=models.CASCADE)
        language = models.TextField()
        body = models.TextField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Photo)
        editor.create_model(Caption)
    photos = Photo.objects.using(pg.ALIAS)
    captions = Caption.objects.using(pg.ALIAS)
    moon = photos.create(title="Moon")
    sun = photos.create(title="Sun")
    captions.create(photo=moon, language="en", body="Moonrise")
    captions.create(photo=moon, language="de", body="Mondaufgang")
    captions.create(photo=sun, language="de", body="Sonnenaufgang")

    compile_sql = _orm_resolved.compile_statement
    execute = async_orm._Statement.execute
    cursor_execute = CursorWrapper.execute

    def observe(cursor, sql, params=None):
        if cursor.db.alias == pg.ALIAS and Photo._meta.db_table in sql:
            executed.append((threading.get_ident(), sql))
        return cursor_execute(cursor, sql, params)

    def record(compiler, **kwargs):
        result = compile_sql(compiler, **kwargs)
        if result is not None and compiler.query.model is Photo:
            compiled.append((threading.get_ident(), kwargs.get("extensions"), result[0]))
        return result

    def submit(statement, sql, params=None):
        if Photo._meta.db_table in sql:
            sent.append((asyncio.get_running_loop(), sql))
        execute(statement, sql, params)

    monkeypatch.setattr(CursorWrapper, "execute", observe)
    monkeypatch.setattr(_orm_resolved, "compile_statement", record)
    monkeypatch.setattr(async_orm._Statement, "execute", submit)

    @sync_to_async
    def fetch():
        results = []
        for photo in photos.select_related("caption").order_by("title"):
            caption = photo._state.fields_cache["caption"]
            results.append((photo.title, caption.body if caption else None))
        return threading.get_ident(), results

    api = BoltAPI()

    @api.get("/captions")
    async def captions_route():
        worker, rows = await fetch()
        assert rows == [("Moon", "Moonrise"), ("Sun", None)]
        assert worker != threading.get_ident()
        assert events == [("resolve", worker), ("sql", worker, 7)]
        assert len(compiled) == len(executed) == 1
        assert compiled[0][:2] == (worker, True)
        assert executed[0][0] == worker
        assert executed[0][1] is compiled[0][2]
        assert not sent
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/captions")
        assert response.status_code == 200, response.text
