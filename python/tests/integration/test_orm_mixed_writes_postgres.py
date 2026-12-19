"""Exercise worker-owned files and JSON alongside SQL expressions on PostgreSQL."""

from __future__ import annotations

import threading
from datetime import date

import pytest
from asgiref.sync import sync_to_async
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, models, transaction
from django.db.models import F, Subquery, Value
from django.db.models.functions import Lower
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test import override_settings
from django.test.utils import isolate_apps
from django.utils.functional import lazy

from django_bolt import BoltAPI, _orm_resolved
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.integration.test_loop_native import check

on_loop = pg.on_loop


@pytest.mark.postgres
@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
@isolate_apps()
def test_mixed_bulk_writes_keep_hooks_rows_and_rollback(on_loop, monkeypatch):
    class Asset(models.Model):
        name = models.CharField(max_length=64, unique=True)
        path = models.FileField()
        payload = models.JSONField(encoder=DjangoJSONEncoder)
        score = models.IntegerField()

        class Meta:
            app_label = "mixed_writes"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Asset)

    rows = Asset.objects.using(pg.ALIAS)
    native = _orm_resolved.compile_statement
    rendered = []
    loads = []

    def trace(compiler, **kwargs):
        statement = native(compiler, **kwargs)
        if (
            statement is not None
            and compiler.query.model is Asset
            and isinstance(compiler.query, (InsertQuery, UpdateQuery))
        ):
            rendered.append(type(compiler.query))
        return statement

    def name(value):
        loads.append((value, threading.get_ident()))
        return value

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)
    loaded = lazy(name, str)

    def make(text, score):
        return Asset(
            name=Lower(Value(loaded(text), output_field=Asset._meta.get_field("name"))),
            path=f"uploads/{text}.bin",
            payload=Value({"d": date(2026, 5, 6)}, output_field=Asset._meta.get_field("payload")),
            score=score,
        )

    @sync_to_async
    def changes():
        owner = threading.get_ident()
        columns = rows.order_by("name").values_list("name", "path", "payload", "score")
        with transaction.atomic(using=pg.ALIAS):
            first, second = rows.bulk_create([make("LEFT", Value(1)), make("RIGHT", Value(2) + 3)])
            expected = {"d": "2026-05-06"}
            assert list(columns.all()) == [
                ("left", "uploads/LEFT.bin", expected, 1),
                ("right", "uploads/RIGHT.bin", expected, 5),
            ]
            rows.bulk_create(
                [make("LEFT", Subquery(rows.filter(pk=second.pk).values("score")[:1]))],
                update_conflicts=True,
                unique_fields=["name"],
                update_fields=["score"],
            )
            first.path = "changed.txt"
            first.score = F("score") + 2
            assert rows.bulk_update([first], ["path", "score"]) == 1
            assert list(columns.all()) == [
                ("left", "changed.txt", expected, 7),
                ("right", "uploads/RIGHT.bin", expected, 5),
            ]
            assert rendered == [InsertQuery, InsertQuery, UpdateQuery]
            assert loads == [("LEFT", owner), ("RIGHT", owner), ("LEFT", owner)]
            transaction.set_rollback(True, using=pg.ALIAS)
        assert not rows.exists()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await changes()
        return {"ok": True}

    check(api)
