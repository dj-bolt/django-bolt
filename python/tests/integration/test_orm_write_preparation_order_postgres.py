"""Write preparation preserves batch order and application callback ownership."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.core.exceptions import SynchronousOnlyOperation
from django.db import IntegrityError, NotSupportedError, connections, models
from django.db.backends.postgresql.operations import DatabaseOperations
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("timestamps", [False, True])
@isolate_apps()
def test_bulk_write_preserves_error_order_object_state_and_rollback(on_loop, timestamps):
    class Entry(models.Model):
        if timestamps:
            created = models.DateTimeField(auto_now_add=True)
        label = models.CharField(max_length=30, unique=True)
        number = models.IntegerField()

        class Meta:
            app_label = "write_order"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    items = Entry.objects.using(pg.ALIAS)
    collision, left, right = items.bulk_create(
        [Entry(label=label, number=1) for label in ("duplicate", "left", "right")]
    )

    def invalid(*, explicit=False, duplicate=False):
        first = Entry(pk=500 if explicit else None, label=collision.label if duplicate else "new", number=1)
        second = Entry(label="bad", number="not a number")
        return [first, second]

    def state(rows):
        return [(row.pk, row._state.db, row._state.adding, getattr(row, "created", None) is not None) for row in rows]

    expected = {}
    for explicit in (False, True):
        for duplicate in (False, True):
            rows = invalid(explicit=explicit, duplicate=duplicate)
            with pytest.raises(IntegrityError if duplicate else ValueError):
                items.bulk_create(rows, batch_size=1)
            expected[explicit, duplicate] = state(rows)

    api = BoltAPI()

    async def duplicate_before_invalid_reference():
        rows = [Entry(label=collision.label, number=1), Entry(label="bad", number=models.F("number"))]
        with pytest.raises(IntegrityError):
            await items.abulk_create(rows, batch_size=1)
        assert rows[0].pk is None and rows[1].pk is None
        assert getattr(rows[1], "created", None) is None
        assert await items.acount() == 3

    @api.get("/read")
    async def read():
        await duplicate_before_invalid_reference()
        async with async_orm.atomic(pg.ALIAS):
            await duplicate_before_invalid_reference()
            for (explicit, duplicate), reference in expected.items():
                rows = invalid(explicit=explicit, duplicate=duplicate)
                with pytest.raises(IntegrityError if duplicate else ValueError):
                    await items.abulk_create(rows, batch_size=1)
                assert state(rows) == reference
                assert await items.acount() == 3

            right.number = "not a number"
            for duplicate in (True, False):
                left.label = collision.label if duplicate else "changed"
                with pytest.raises(IntegrityError if duplicate else ValueError):
                    await items.abulk_update([left, right], ["label", "number"], batch_size=1)
                assert (await items.aget(pk=left.pk)).label == "left"
            assert await items.filter(pk=right.pk).aupdate(number=2) == 1
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
    assert items.get(pk=right.pk).number == 2


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@isolate_apps()
def test_nonstandard_value_conversions_run_once_on_the_worker(on_loop):
    calls = []

    class Number:
        def __init__(self, value, loop_thread):
            self.value = value
            self.loop_thread = loop_thread

        def __int__(self):
            calls.append(self.value)
            if get_ident() == self.loop_thread:
                raise SynchronousOnlyOperation("This conversion requires the Django worker.")
            return self.value

    class Entry(models.Model):
        number = models.IntegerField()

        class Meta:
            app_label = "write_order"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    items = Entry.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        owner = get_ident()
        first = await items.acreate(number=Number(1, owner))
        first.number = Number(2, owner)
        await first.asave()
        assert await items.filter(pk=first.pk).aupdate(number=Number(3, owner)) == 1
        left, right = await items.abulk_create([Entry(number=4), Entry(number=Number(5, owner))], batch_size=1)
        left.number = 6
        right.number = Number(7, owner)
        assert await items.abulk_update([left, right], ["number"], batch_size=1) == 2
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await items.aupdate(number=Number(8, owner))
            assert [row.number async for row in items.order_by("pk")] == [3, 6, 7]
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
    assert calls == [1, 2, 3, 5, 7]


@pytest.mark.parametrize("opaque", [False, True], ids=["adapter_error", "opaque_parameter"])
@isolate_apps()
def test_backend_preparation_uses_the_owning_worker(on_loop, monkeypatch, opaque):
    class Adapted(int):
        pass

    class Entry(models.Model):
        number = models.IntegerField()

        class Meta:
            app_label = "write_order"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    items = Entry.objects.using(pg.ALIAS)
    initial = items.create(number=1)
    adapter = DatabaseOperations.adapt_integerfield_value
    calls = []
    api = BoltAPI()

    @api.get("/read")
    async def read():
        owner = get_ident()

        def adapt(ops, value, internal_type):
            if value == 8317:
                calls.append(get_ident())
                if get_ident() == owner:
                    raise SynchronousOnlyOperation("This adapter requires the Django worker.")
                value += 1
                if opaque:
                    return Adapted(value)
            return adapter(ops, value, internal_type)

        with monkeypatch.context() as patch:
            patch.setattr(DatabaseOperations, "adapt_integerfield_value", adapt)
            assert await items.filter(pk=initial.pk).aupdate(number=8317) == 1
        assert len(calls) == 1 and calls[0] != owner

        # Instance-specific operations belong to this wrapper. Retrying on
        # a different one would silently bypass the rejection and write 42.
        operations = connections[pg.ALIAS].ops
        attempts = []
        other = await items.acreate(number=2)
        error = NotSupportedError if opaque else SynchronousOnlyOperation
        message = "connection-local adapters" if opaque else "owning wrapper"

        def reject(value, internal_type):
            if value == 42:
                attempts.append(get_ident())
                if opaque:
                    return Adapted(value + 1)
                raise SynchronousOnlyOperation("Rejected on the owning wrapper.")
            return adapter(operations, value, internal_type)

        with monkeypatch.context() as patch:
            patch.setattr(operations, "adapt_integerfield_value", reject)
            initial.number = 42
            with pytest.raises(error, match=message):
                await items.acreate(number=42)
            with pytest.raises(error, match=message):
                await initial.asave(using=pg.ALIAS)
            with pytest.raises(error, match=message):
                await items.aupdate(number=42)
            with pytest.raises(error, match=message):
                await items.abulk_create([Entry(number=42)])
            with pytest.raises(error, match=message):
                await items.abulk_update([initial], ["number"])
            with pytest.raises(error, match=message):
                await items.abulk_create([Entry(number=21), Entry(number=42)], batch_size=1)
            other.number = 21
            with pytest.raises(error, match=message):
                await items.abulk_update([other, initial], ["number"], batch_size=1)
        assert attempts == [owner] * 7
        assert [item.number async for item in items.order_by("pk")] == [8318, 2]
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
