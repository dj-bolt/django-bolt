"""Inserts retrieve server defaults on the transaction's connection."""

from __future__ import annotations

from threading import get_ident

import django
import pytest
from django.db import DatabaseError, IntegrityError, NotSupportedError, connections, models
from django.db.backends.signals import connection_created
from django.db.models import Value
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Lower, Now, Upper
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_transaction, async_orm

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_upsert, test_loop_writes
from .test_loop_expression_inserts import native_inserts
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
bulk_writes = test_loop_writes.bulk_writes
statements = test_loop_upsert.statements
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


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("leased", [False, True])
def test_bulk_defaults_preserve_django_column_and_object_order(entry, bulk_writes, leased):
    entries = entry.objects.using(pg.ALIAS)

    def objects():
        return [
            entry(),
            entry(pk=200, label="explicit"),
            entry(label="override", rank=8, stamp=900),
            entry(pk=201, rank=Value(11) + Value(2)),
            entry(),
        ]

    def state(items):
        return [
            (
                obj.pk,
                obj.label,
                obj.rank,
                obj.stamp,
                obj.count,
                obj.created is not None,
                obj._state.adding,
                obj._state.db,
            )
            for obj in items
        ]

    reference = entries.bulk_create(objects(), batch_size=2)
    expected = state(reference)
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(f"TRUNCATE {entry._meta.db_table} RESTART IDENTITY")
        cursor.execute("ALTER SEQUENCE insert_stamp RESTART WITH 401")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        items = objects()

        async def insert():
            with native_inserts():
                result = await entries.abulk_create(items, batch_size=2)
            assert all(obj is supplied for obj, supplied in zip(result, items, strict=True))
            assert state(result) == expected
            for item in items:
                stored = await entries.aget(pk=item.pk)
                assert (stored.created, stored.stamp, stored.label) == (item.created, item.stamp, item.label)

        if leased:
            with pytest.raises(RuntimeError, match="roll back"):
                async with async_orm.atomic(pg.ALIAS):
                    await insert()
                    raise RuntimeError("roll back")
            assert not await entries.aexists()
        else:
            await insert()
            assert await entries.acount() == len(items)
        return {"ok": True}

    check(api)
    assert len(bulk_writes) == 3


def test_bulk_database_defaults_json_conflicts_and_rollback(bulk_writes):
    api = BoltAPI()
    with isolate_apps():

        class Record(models.Model):
            token = models.CharField(max_length=16, unique=True)
            payload = models.JSONField(null=True, db_default={"items": [None, True]})
            rank = models.IntegerField(db_default=19)
            created = models.DateTimeField(auto_now_add=True)

            class Meta:
                app_label = "insert_defaults"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Record)

        @api.get("/read")
        async def read():
            rows = Record.objects.using(pg.ALIAS)
            async with async_orm.atomic(pg.ALIAS):
                with native_inserts():
                    first, second = await rows.abulk_create(
                        [Record(token="first"), Record(token="second", payload=None)], batch_size=1
                    )
                    assert first.payload == {"items": [None, True]} and first.rank == 19
                    assert second.payload is None and second.rank == 19
                    assert await rows.filter(pk=second.pk, payload__isnull=True).aexists()
                    (changed,) = await rows.abulk_create(
                        [Record(pk=501, token="first", payload={"ignored": True}, rank=5)],
                        update_conflicts=True,
                        update_fields=["rank"],
                        unique_fields=["token"],
                    )
                    assert changed.pk == (first.pk if django.VERSION >= (6, 1) else 501)
                    assert changed.payload == first.payload and changed.rank == 5
                    (ignored,) = await rows.abulk_create([Record(token="first")], ignore_conflicts=True)
                    assert ignored.pk is None and ignored._state.adding
                    assert isinstance(ignored.payload, DatabaseDefault)
                    loser = Record(pk=600, token="lost")
                    with pytest.raises(IntegrityError):
                        await rows.abulk_create([loser, Record(token="first")])
                    assert loser.rank == 19 and not loser._state.adding
                assert not await rows.filter(token="lost").aexists()
                assert (await rows.aget(pk=first.pk)).rank == 5
            assert await rows.acount() == 2
            return {"ok": True}

        check(api)


@pytest.mark.parametrize("hook", ["converter", "late_converter", "late_pre_save"])
def test_bulk_default_hooks_stay_on_worker(entry, monkeypatch, hook):
    api = BoltAPI()
    calls = []
    original = models.CharField.get_db_converters
    field = entry._meta.get_field("label")

    def convert(value, expression, connection):
        calls.append(get_ident())
        return value.lower()

    def converters(column, connection):
        return [convert] if column is field else original(column, connection)

    def prepare(instance, add):
        calls.append(get_ident())
        return "from hook"

    def install(connection, **kwargs):
        if connection.alias != pg.ALIAS:
            return
        if hook == "late_pre_save":
            # A non-returned input must also receive the hook.
            monkeypatch.setitem(vars(entry._meta.get_field("note")), "pre_save", prepare)
        else:
            monkeypatch.setattr(models.CharField, "get_db_converters", converters)

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        items = [entry(), entry(label="MANUAL")]
        if hook.startswith("late_"):
            # The private transaction opens a separate connection after compilation.
            await entries.acount()
            connection_created.connect(install)
            try:
                result = await entries.abulk_create(items, batch_size=1)
            finally:
                connection_created.disconnect(install)
        else:
            monkeypatch.setattr(models.CharField, "get_db_converters", converters)
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await entries.abulk_create(items)
                assert not calls
            result = await entries.abulk_create(items)
        if hook == "late_pre_save":
            assert await entries.filter(note="from hook").acount() == 2
        else:
            assert [obj.label for obj in result] == ["generated", "manual"]
        assert len(calls) == 2 and get_ident() not in calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("leased", [False, True])
def test_upserts_return_database_defaults_and_preserve_existing_values(entry, statements, leased):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)

        async def write():
            first, created = await entries.aget_or_create(note="first")
            assert created and first.pk and first._state.db == pg.ALIAS and not first._state.adding
            assert (first.label, first.rank, first.count, first.stamp) == ("GENERATED", 5, 2, 401)
            same, created = await entries.aget_or_create(note="first", defaults={"rank": 50})
            assert not created and same.pk == first.pk
            assert (same.rank, same.stamp, same.created) == (5, first.stamp, first.created)

            params = {
                "pk": 500,
                "create_defaults": {"rank": 7, "note": "second"},
                "defaults": {"label": "changed", "count": 0},
            }
            second, created = await entries.aupdate_or_create(**params)
            assert created and second.pk == 500 and second._state.db == pg.ALIAS
            assert (second.label, second.rank, second.count, second.stamp) == ("GENERATED", 7, 2, 402)
            updated, created = await entries.aupdate_or_create(**params)
            assert not created and updated.created == second.created
            assert (updated.label, updated.rank, updated.count, updated.stamp) == ("changed", 7, 0, 402)
            assert (await entries.aget(pk=second.pk)).label == "changed"
            assert await entries.acount() == 2

        if leased:
            with pytest.raises(RuntimeError, match="roll back"):
                async with async_orm.atomic(pg.ALIAS):
                    await write()
                    raise RuntimeError("roll back")
            assert not await entries.aexists()
        else:
            await write()
        return {"ok": True}

    check(api)
    assert sum(sql.startswith("INSERT") for sql in statements) == 2
    assert sum("FOR UPDATE" in sql for sql in statements) == 2
    assert sum(sql.startswith("UPDATE") for sql in statements) == 1


@pytest.mark.parametrize("locked", [False, True])
def test_default_upsert_integrity_failure_preserves_outer_lease(entry, locked):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        write = entries.aupdate_or_create if locked else entries.aget_or_create
        async with async_orm.atomic(pg.ALIAS):
            original = await entries.acreate(pk=123, note="original")
            with pytest.raises(IntegrityError):
                await write(pk=original.pk, note="missing")
            saved, created = await write(note="different")
            assert created and saved.stamp == 403
            assert (await entries.aget(pk=original.pk)).note == "original"
            assert await entries.acount() == 2
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("locked", [False, True])
def test_default_upsert_rechecks_the_factory_when_opening_its_lease(entry, monkeypatch, locked):
    api = BoltAPI()
    field = entry._meta.get_field("label")
    calls = []

    def custom():
        calls.append(get_ident())
        return "from worker"

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            monkeypatch.setitem(vars(field), "_get_default", custom)

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        await entries.acount()
        connection_created.connect(install)
        try:
            write = entries.aupdate_or_create if locked else entries.aget_or_create
            row, created = await write(pk=101)
        finally:
            connection_created.disconnect(install)
        assert created and row.label == "from worker" and row.stamp == 401
        assert len(calls) == 1 and calls[0] != get_ident()
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await write(pk=102)
            assert len(calls) == 1
        assert await entries.acount() == 1
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["has_default", "has_db_default", "get_default"])
def test_upsert_checks_replaced_default_methods_before_calling_them(entry, monkeypatch, method):
    api = BoltAPI()
    field = entry._meta.get_field("label")
    original = getattr(models.CharField, method)
    calls = []

    def inspect_default(column):
        if column is field:
            calls.append(get_ident())
        return original(column)

    @api.get("/read")
    async def read():
        entries = entry.objects.using(pg.ALIAS)
        await entries.acreate()
        monkeypatch.setattr(models.CharField, method, inspect_default)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await entries.aget_or_create(pk=10)
        assert not calls
        row, created = await entries.aget_or_create(pk=10)
        assert created and row.label == "GENERATED"
        assert get_ident() not in calls
        return {"ok": True}

    check(api)
