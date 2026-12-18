"""Single-row inserts retrieve server defaults on the transaction's connection."""

from __future__ import annotations

from threading import get_ident

import django
import pytest
from django.db import DatabaseError, NotSupportedError, connections, models
from django.db.models import Value
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Lower, Now, Upper
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_transaction, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_expression_inserts import native_inserts
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def entry(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), isolate_apps():

        class Entry(models.Model):
            # An explicitly declared AutoField needn't be the first returned column.
            label = models.CharField(max_length=40, db_default=Upper(Value("generated")))
            key = models.BigAutoField(primary_key=True)
            created = models.DateTimeField(db_default=Now())
            count = models.IntegerField(default=2, db_default=9)
            rank = models.IntegerField(db_default=5)
            note = models.TextField(default="")
            stamp = models.BigIntegerField(
                db_default=models.Func(Value("insert_stamp"), function="nextval", output_field=models.BigIntegerField())
            )

            class Meta:
                app_label = "insert_defaults"

        connection = connections[pg.ALIAS]
        with connection.cursor() as cursor:
            cursor.execute("CREATE SEQUENCE insert_stamp START 401")
        with connection.schema_editor() as editor:
            editor.create_model(Entry)
        yield Entry
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_db_defaults_and_overrides_in_model_order(entry):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        note = Upper(Value("note"))
        async with async_orm.atomic(pg.ALIAS):
            with native_inserts():
                first = await entries.acreate()
                forced = entry(pk=1001, rank=Value(7) + Value(1), label=Lower(Value("OVERRIDE")), note=note)
                await forced.asave(force_insert=True, using=pg.ALIAS)
                explicit = await entries.acreate(label="explicit", rank=0, count=0, stamp=999, created=first.created)
                last = entry()
                await last.asave(using=pg.ALIAS)
            assert (first.label, first.rank, first.count, first.stamp) == ("GENERATED", 5, 2, 401)
            assert (forced.pk, forced.label, forced.rank, forced.stamp) == (1001, "override", 8, 402)
            assert (explicit.label, explicit.rank, explicit.count, explicit.stamp) == ("explicit", 0, 0, 999)
            assert last.stamp == 403
            if django.VERSION < (6, 0):
                assert forced.note is note
            else:
                assert forced.note == "NOTE"
            for row in (first, forced, explicit, last):
                assert row.pk and not row._state.adding and row._state.db == pg.ALIAS
                saved = await entries.aget(pk=row.pk)
                assert saved.created == row.created and row.created is not None
                assert (row.label, row.rank, row.stamp) == (saved.label, saved.rank, saved.stamp)
        return {"ok": True}

    check(api)


def test_server_default_insert_rolls_back_without_replay(entry):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        with pytest.raises(RuntimeError, match="roll back"):
            async with async_orm.atomic(pg.ALIAS):
                row = await entries.acreate()
                assert row.stamp == 401 and await entries.filter(pk=row.pk).aexists()
                raise RuntimeError("roll back")
        assert not await entries.aexists()
        # PostgreSQL sequences advance even for rolled-back statements.
        assert (await entries.acreate()).stamp == 402
        return {"ok": True}

    check(api)


def test_loaded_default_columns_update_and_missing_row_insert(entry, monkeypatch):
    api = BoltAPI()
    statements = []
    pool = _orm_transaction._TransactionPool
    command, insert = pool.command, pool.insert

    async def record_update(self, wrapper, sql, params):
        count = await command(self, wrapper, sql, params)
        statements.append((sql.split()[0], count))
        return count

    async def record_insert(self, wrapper, sql, params):
        rows = await insert(self, wrapper, sql, params)
        statements.append((sql.split()[0], len(rows)))
        return rows

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        original = await entries.acreate()
        with monkeypatch.context() as patch:
            patch.setattr(pool, "command", record_update)
            patch.setattr(pool, "insert", record_insert)
            with pytest.raises(RuntimeError, match="roll back"):
                async with async_orm.atomic(pg.ALIAS):
                    current = await entries.aget(pk=original.pk)
                    with compiled_natively():
                        current.label = "changed"
                        await current.asave(update_fields=["label"])
                        assert (await entries.aget(pk=original.pk)).label == "changed"
                        current.pk = 1010
                        with pytest.raises(getattr(entry, "NotUpdated", DatabaseError), match="Forced update"):
                            await current.asave(force_update=True)
                        await current.asave()
                        assert current.pk == 1010 and not current._state.adding and current._state.db == pg.ALIAS
                        copied = await entries.aget(pk=current.pk)
                        assert (copied.label, copied.stamp, copied.created) == ("changed", 401, original.created)
                    raise RuntimeError("roll back")
        assert statements == [("UPDATE", 1), ("UPDATE", 0), ("UPDATE", 0), ("INSERT", 1)]
        assert (await entries.aget()).label == "GENERATED"
        assert (await entries.acreate()).stamp == 402
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_last_default_column_cannot_be_omitted(on_loop):
    api = BoltAPI()
    with isolate_apps():

        class OnlyDefault(models.Model):
            number = models.IntegerField(db_default=17)

            class Meta:
                app_label = "insert_defaults"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(OnlyDefault)

        @api.get("/read")
        async def read():
            async with async_orm.atomic(pg.ALIAS):
                with native_inserts():
                    row = await OnlyDefault.objects.using(pg.ALIAS).acreate()
                assert row.pk and row.number == 17
            return {"ok": True}

        check(api)


@pytest.mark.parametrize("hook", ["default", "converter", "constructor"])
def test_replaced_db_default_hooks_stay_on_the_worker(entry, monkeypatch, hook):
    api = BoltAPI()
    field = entry._meta.get_field("label")
    calls = []

    def default():
        calls.append(get_ident())
        return "custom"

    new = DatabaseDefault.__new__

    def construct(cls, *args, **kwargs):
        if kwargs.get("output_field") is field:
            calls.append(get_ident())
        return new(cls, *args, **kwargs)

    def convert(value, expression, connection):
        calls.append(get_ident())
        return value.lower()

    original = models.CharField.get_db_converters

    def converters(column, connection):
        if column is field:
            return [convert]
        return original(column, connection)

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        # Warm the ordinary path before replacing a cached factory or a class hook.
        async with async_orm.atomic(pg.ALIAS):
            assert (await entries.acreate()).label == "GENERATED"
        if hook == "default":
            monkeypatch.setattr(field, "_get_default", default)
        elif hook == "constructor":
            monkeypatch.delitem(vars(field), "_get_default", raising=False)
            monkeypatch.setattr(DatabaseDefault, "__new__", staticmethod(construct))
        else:
            monkeypatch.setattr(models.CharField, "get_db_converters", converters)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await entries.acreate()
            assert not calls
        row = await entries.acreate()
        assert row.label == {"default": "custom", "converter": "generated", "constructor": "GENERATED"}[hook]
        assert len(calls) == 1 and calls[0] != get_ident()
        assert row.stamp == 402
        return {"ok": True}

    check(api)
