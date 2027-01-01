"""Single-row expression INSERTs keep Django's model state and transaction."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from decimal import Decimal
from threading import get_ident
from uuid import uuid4

import django
import pytest
from django.core.exceptions import FieldError
from django.db import NotSupportedError, connections, models
from django.db.models import F, Subquery, Value
from django.db.models.functions import Coalesce, Concat, Lower, Upper
from django.db.models.sql.compiler import SQLCompiler, SQLInsertCompiler
from django.db.transaction import TransactionManagementError
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_transaction, async_orm
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_writes
from .test_loop_native import check

on_loop = pg.on_loop
record = test_loop_native_writes.record
pytestmark = pytest.mark.postgres


@contextmanager
def native_inserts():
    calls = []
    codes = {SQLCompiler.as_sql.__code__, SQLInsertCompiler.as_sql.__code__}
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code in codes:
            calls.append(frame.f_code.co_qualname)

    try:
        sys.setprofile(observe)
        yield
    finally:
        sys.setprofile(previous)
    assert not calls


def check_insert(obj, **values):
    assert obj.pk and not obj._state.adding and obj._state.db == pg.ALIAS
    for name, (expression, expected) in values.items():
        if django.VERSION < (6, 0):
            assert getattr(obj, name) is expression
        else:
            assert getattr(obj, name) == expected


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_locked_subquery_for_create_and_forced_insert(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        locked = tags.filter(name="rust").select_for_update().values("name")[:1]
        text = Subquery(locked)
        name = Lower(Value("EXPLICIT"))
        label = Concat(Value("via "), Subquery(locked))
        fallback = Coalesce(locked, Value("unknown"))
        async with async_orm.atomic(pg.ALIAS):
            with native_inserts():
                created = await tags.acreate(name="new", description=text)
                direct = await tags.acreate(name="direct", description=locked)
                nested = await tags.acreate(name="nested", description=fallback)
                forced = Tag(pk=5100, name=name, description=label)
                await forced.asave(force_insert=True, using=pg.ALIAS)
            check_insert(created, description=(text, "rust"))
            check_insert(direct, description=(locked, "rust"))
            check_insert(nested, description=(fallback, "rust"))
            check_insert(forced, name=(name, "explicit"), description=(label, "via rust"))
            assert forced.pk == 5100
            assert tags._for_write
            assert (await tags.aget(name="new")).description == "rust"
            assert await tags.filter(name__in=["direct", "nested"], description="rust").acount() == 2
        assert (await tags.aget(name="explicit")).description == "via rust"
        assert locked._result_cache is None
        with pytest.raises(TransactionManagementError, match="outside of a transaction"):
            await tags.acreate(name="without-lock", description=Subquery(locked))
        assert not await tags.filter(name="without-lock").aexists()
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_static_expression_default_and_ordinary_factory(on_loop):
    api = BoltAPI()
    default = Upper(Value("default"))
    with isolate_apps():

        class Entry(models.Model):
            name = models.CharField(max_length=30, default=default)
            token = models.UUIDField(default=uuid4)

            class Meta:
                app_label = "expression_inserts"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Entry)

        @api.get("/read")
        async def read():
            entries = Entry.objects.using(pg.ALIAS)
            async with async_orm.atomic(pg.ALIAS):
                with native_inserts():
                    row = await entries.acreate()
                check_insert(row, name=(default, "DEFAULT"))
                saved = await entries.aget(pk=row.pk)
                assert saved.name == "DEFAULT" and saved.token == row.token
            return {"ok": True}

        check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_insert_uses_live_converters_for_every_returned_expression(on_loop, monkeypatch):
    api = BoltAPI()
    field = Tag._meta.get_field("description")
    original = _orm_transaction._TransactionPool.insert
    converted = []

    def convert(value, expression, connection):
        converted.append((expression.target, connection.alias))
        return value.upper()

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        label = Value("from database")
        async with async_orm.atomic(pg.ALIAS):
            with monkeypatch.context() as patch:

                async def insert(pool, wrapper, sql, params):
                    rows = await original(pool, wrapper, sql, params)
                    patch.setattr(field, "get_db_converters", lambda _connection: [convert])
                    return rows

                patch.setattr(_orm_transaction._TransactionPool, "insert", insert)
                row = await tags.acreate(name="converted", description=label)
            check_insert(row, description=(label, "FROM DATABASE"))
            assert converted == ([(field, pg.ALIAS)] if django.VERSION >= (6, 0) else [])
            assert (await tags.aget(pk=row.pk)).description == "from database"
        return {"ok": True}

    check(api)


def test_insert_returning_fields_follow_model_order_and_pre_save(record):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = record.objects.using(pg.ALIAS)
        label = Upper(Value("item"))
        price = Value(Decimal("4.25")) + Value(Decimal("0.25"))
        token = uuid4()
        identifier = Value(token)
        # Supply the expressions out of model order. auto_now_add replaces
        # the typed NULL before Django chooses which columns to refresh.
        row = record(
            token=identifier, timestamp=Value(None, output_field=models.DateTimeField()), price=price, label=label
        )
        async with async_orm.atomic(pg.ALIAS):
            with native_inserts():
                await row.asave(using=pg.ALIAS)
            check_insert(row, label=(label, "ITEM"), price=(price, Decimal("4.50")), token=(identifier, token))
            saved = await rows.aget(pk=row.pk)
            assert saved.timestamp == row.timestamp and row.timestamp is not None
            assert saved.count == row.count == 0
            assert (saved.label, saved.price, saved.token) == ("ITEM", Decimal("4.50"), token)
            owner = Subquery(rows.filter(label="ITEM").values("pk")[:1])
            with native_inserts():
                related = await rows.acreate(label="child", owner_id=owner)
            check_insert(related, owner_id=(owner, row.pk))
            assert (await rows.aget(pk=related.pk)).owner_id == row.pk
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_expression_validation_and_rollback(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        with pytest.raises(RuntimeError, match="roll back"):
            async with async_orm.atomic(pg.ALIAS):
                with native_inserts():
                    with pytest.raises(ValueError, match="F.*expressions can only be used to update"):
                        await tags.acreate(name=F("name"))
                    with pytest.raises(FieldError, match="Aggregate functions are not allowed"):
                        await tags.acreate(name=models.Count("*"))
                    await tags.acreate(name=Lower(Value("ROLLBACK")))
                assert await tags.filter(name="rollback").aexists()
                raise RuntimeError("roll back")
        assert not await tags.filter(name="rollback").aexists()
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_custom_operand_stays_on_its_django_worker(on_loop):
    api = BoltAPI()
    calls = []

    class CustomValue(Value):
        def resolve_expression(self, *args, **kwargs):
            calls.append(get_ident())
            return super().resolve_expression(*args, **kwargs)

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        expression = Lower(CustomValue("HOOK"))
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await tags.acreate(name=expression)
            assert not calls
        obj = await tags.acreate(name=expression)
        assert len(calls) == 1 and calls[0] != get_ident()
        assert (await tags.aget(pk=obj.pk)).name == "hook"
        return {"ok": True}

    check(api)
