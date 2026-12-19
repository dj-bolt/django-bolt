"""Django owns result conversion when Rust compiles predicates on the same field."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_resolved, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@isolate_apps()
@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_worker_converts_filtered_columns_and_literals_once(on_loop):
    converted = []

    class LowerText(models.CharField):
        def from_db_value(self, value, expression, connection):
            converted.append((value, connection, threading.get_ident()))
            return value.lower()

    class Message(models.Model):
        title = LowerText(max_length=32)

        class Meta:
            app_label = "orm_converter_filter"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Message)
    rows = Message.objects.using(pg.ALIAS)
    rows.bulk_create([Message(title="SENT"), Message(title="DRAFT")])
    api = BoltAPI()

    @sync_to_async
    def read():
        db = connections[pg.ALIAS]
        thread = threading.get_ident()
        with compiled_natively():
            row = (
                rows.filter(title__startswith="SE").annotate(status=models.Value("OK", output_field=LowerText())).get()
            )
            assert (row.title, row.status) == ("sent", "ok")
            assert list(rows.filter(title__in=["DRAFT", "UNKNOWN"]).values_list("title", flat=True)) == ["draft"]
            assert rows.filter(title="SENT").exists()
        assert converted == [(value, db, thread) for value in ("SENT", "OK", "DRAFT")]

    @api.get("/read")
    async def endpoint():
        await read()
        return {"ok": True}

    check(api)


@isolate_apps()
@pytest.mark.parametrize("location", ["class", "instance"])
def test_changed_value_preparation_runs_once_on_the_original_field(on_loop, monkeypatch, location):
    calls = []

    class LowerText(models.CharField):
        def from_db_value(self, value, expression, connection):
            return value.lower()

    field = LowerText(max_length=8)
    literal = models.Value("SENT", output_field=field)
    query = pg._posts().filter(title="Loops").annotate(status=literal).values_list("status", flat=True)

    def compiler():
        return query.query.clone().get_compiler(connection=connections[pg.ALIAS])

    def prepare(self, value, connection, prepared=False):
        assert self is field
        calls.append((value, connection))
        return "READY"

    async_orm.configure()
    assert _orm_resolved.compile_statement(compiler(), extensions=True) == compiler().as_sql()
    if location == "class":
        monkeypatch.setattr(LowerText, "get_db_prep_value", prepare)
    else:
        monkeypatch.setattr(field, "get_db_prep_value", prepare.__get__(field))
    assert _orm_resolved.compile_statement(compiler(), extensions=True) is None
    assert not calls
    assert list(query) == ["ready"]
    assert calls == [("SENT", connections[pg.ALIAS])]
