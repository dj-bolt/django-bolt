"""Application field hooks can narrow an UPDATE or change the upsert target."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models, transaction
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@isolate_apps()
def test_write_hook_limits_rows_and_does_not_repeat_on_error(on_loop):
    calls = []

    def restrict(compiler, value):
        if type(compiler.query) is InsertQuery and compiler.query.on_conflict is not None:
            calls.append((value, threading.get_ident()))
            if value == 50:
                raise ValueError("application rejected upsert")
            compiler.query.update_fields = [Item._meta.get_field("score")]
            return
        if type(compiler.query) is not UpdateQuery:
            return
        calls.append((value, threading.get_ident()))
        if value == 30:
            raise ValueError("application rejected value")
        compiler.query.add_q(models.Q(pk__in=[] if value == 20 else [target.pk]))

    class Limited(models.IntegerField):
        def get_placeholder(self, value, compiler, connection):
            restrict(compiler, value)
            return "%s"

        def get_placeholder_sql(self, value, compiler, connection):
            restrict(compiler, value)
            return "%s", (value,)

    class Item(models.Model):
        score = Limited()
        parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)

        class Meta:
            app_label = "worker_hook"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Item)
    items = Item.objects.using(pg.ALIAS)
    root = items.create(score=1)
    target = items.create(score=2, parent=root)
    items.create(score=3, parent=root)

    @sync_to_async
    def work():
        def scores():
            return list(items.order_by("pk").values_list("score", flat=True))

        def upsert(value):
            items.bulk_create(
                [Item(pk=target.pk, score=value)],
                update_conflicts=True,
                update_fields=["parent"],
                unique_fields=["pk"],
            )

        assert items.update(score=10) == 1
        assert scores() == [1, 10, 3]
        with transaction.atomic(using=pg.ALIAS):
            children = items.filter(parent__parent__isnull=True, parent__isnull=False)
            assert children.update(score=11) == 1
            assert scores() == [1, 11, 3]
            assert items.update(score=20) == 0
            with pytest.raises(ValueError, match="application rejected value"), transaction.atomic(using=pg.ALIAS):
                items.update(score=30)
            assert scores() == [1, 11, 3]
            upsert(40)
            with pytest.raises(ValueError, match="application rejected upsert"), transaction.atomic(using=pg.ALIAS):
                upsert(50)
            assert scores() == [1, 40, 3]
            assert items.get(pk=target.pk).parent_id == root.pk
            transaction.set_rollback(True, using=pg.ALIAS)
        assert scores() == [1, 10, 3]
        assert calls == [(value, threading.get_ident()) for value in (10, 11, 20, 30, 40, 50)]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
