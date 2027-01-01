"""Only the SQL for an implicit custom column can run on the event loop."""

from __future__ import annotations

import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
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
def test_custom_column_converters_never_run_on_the_loop(on_loop, monkeypatch):
    prepared = []
    converted = []

    class UpperText(models.TextField):
        def get_prep_value(self, value):
            prepared.append(threading.get_ident())
            return value.upper()

        def from_db_value(self, value, expression, connection):
            converted.append(threading.get_ident())
            return "read " + value

    class Season(models.Model):
        year = models.IntegerField()
        detail = UpperText()

        class Meta:
            app_label = "loop_resolved_metadata"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Season)
    seasons = Season.objects.using(pg.ALIAS)
    seasons.create(year=2023, detail="june")
    seasons.create(year=2024, detail="july")
    prepared.clear()
    converted.clear()

    native = []
    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        result = compile_statement(compiler, **kwargs)
        if result is not None and compiler.query.model is Season:
            native.append(asyncio.get_running_loop())
        return result

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def read():
        worker = threading.get_ident()
        assert [season.detail for season in seasons.filter(year__gt=2023)] == ["read JULY"]
        assert converted == [worker]
        assert not prepared
        assert [season.detail for season in seasons.filter(detail="june")] == ["read JUNE"]
        assert converted == [worker, worker]
        assert prepared == [worker]

    api = BoltAPI()

    @api.get("/read")
    async def endpoint():
        await read()
        assert native == [asyncio.get_running_loop()]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/read")
        assert response.status_code == 200, response.text


@isolate_apps()
def test_explicit_projection_runs_foreign_converters_once_per_result(on_loop, monkeypatch):
    seen = []
    rendered = []

    class Wrapped(models.CharField):
        def from_db_value(self, value, expression, connection):
            seen.append((threading.get_ident(), expression.output_field))
            return value.upper()

    class Label(models.Model):
        word = Wrapped(max_length=15)

        class Meta:
            app_label = "loop_explicit_projection"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Label)
    labels = Label.objects.using(pg.ALIAS)
    labels.create(word="b")
    labels.create(word="a")
    field = Label._meta.get_field("word")
    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        statement = compile_statement(compiler, **kwargs)
        if statement is not None and compiler.query.model is Label:
            rendered.append((threading.get_ident(), kwargs.get("extensions"), compiler.select[0][0].output_field))
        return statement

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def read():
        worker = threading.get_ident()
        assert list(labels.filter(word__isnull=False).order_by("word").values_list("word", flat=True)) == ["A", "B"]
        assert labels.aggregate(m=models.Max("word")) == {"m": "B"}
        assert seen == [(worker, field)] * 3
        assert rendered == [(worker, True, field)] * 2

    api = BoltAPI()

    @api.get("/read")
    async def endpoint():
        await read()
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/read")
        assert response.status_code == 200, response.text


@isolate_apps()
def test_custom_primary_key_adapters_run_once_on_django_worker(on_loop, monkeypatch):
    bindings = []
    loaded = []
    rendered = []

    class ExternalID(models.CharField):
        def get_db_prep_value(self, value, connection, prepared=False):
            bindings.append((threading.get_ident(), value, prepared))
            return "id:" + value

        def from_db_value(self, value, expression, connection):
            loaded.append(threading.get_ident())
            return value.removeprefix("id:")

    class Folder(models.Model):
        name = ExternalID(primary_key=True, max_length=24)

        class Meta:
            app_label = "loop_custom_pk"

    class Page(models.Model):
        folder = models.ForeignKey(Folder, on_delete=models.CASCADE)

        class Meta:
            app_label = "loop_custom_pk"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Folder)
        editor.create_model(Page)
    folders = Folder.objects.using(pg.ALIAS)
    pages = Page.objects.using(pg.ALIAS)
    folder = folders.create(name="main")
    pages.create(folder=folder)
    bindings.clear()
    loaded.clear()

    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        statement = compile_statement(compiler, **kwargs)
        if statement is not None and compiler.query.model in (Page, Folder):
            rendered.append((threading.get_ident(), kwargs.get("extensions")))
        return statement

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def read():
        worker = threading.get_ident()
        assert pages.get(folder=folder).folder_id == "main"
        assert folders.get(pk="main") == folder
        assert list(folders.filter(pk__in=["main", "extra", "main"])) == [folder]
        assert bindings == [(worker, name, True) for name in ("main", "main", "main", "extra")]
        assert loaded == [worker] * 3
        assert rendered == [(worker, True)] * 3

    api = BoltAPI()

    @api.get("/read")
    async def endpoint():
        await read()
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/read")
        assert response.status_code == 200, response.text
