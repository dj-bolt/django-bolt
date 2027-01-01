"""Compare the actual rows selected by Django's generated pk__in lookup."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models, transaction
from django.db.models import Case, F, Value, When
from django.db.models.lookups import In
from django.test import override_settings
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def records(on_loop):
    with isolate_apps("tests"), override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):

        class Owner(models.Model):
            name = models.CharField(max_length=20)

            class Meta:
                app_label = "tests"

        class Record(models.Model):
            owner = models.ForeignKey(Owner, on_delete=models.CASCADE)
            rank = models.IntegerField()
            flag = models.IntegerField(default=0)

            class Meta:
                app_label = "tests"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Owner)
            editor.create_model(Record)
        owners = Owner.objects.using(pg.ALIAS)
        second = owners.create(name="second")
        first = owners.create(name="first")
        rows = Record.objects.using(pg.ALIAS)
        key = rows.create(owner=first, rank=41).pk
        rows.create(owner=second, rank=key)
        rows.create(owner=second, rank=key - 1)
        yield rows
    async_orm.configure()


def test_joined_update_uses_the_first_matching_annotation_prefix(records):
    def targets(owner):
        joined = records.filter(owner__name=owner)
        return (
            records.alias(pk=F("rank")).filter(owner__name=owner),
            joined.annotate(pk=F("rank") + 1),
            joined.alias(pk__in=F("flag")).alias(pk=F("rank")),
            joined.alias(pk=F("rank")).alias(pk__in=F("flag")),
            joined.alias(pk=Case(When(rank=41, then=Value(0)), default=F("rank"))),
            joined.alias(pk=F("owner_id")),
        )

    def flags():
        return records.order_by("id").values_list("flag", flat=True)

    def exercise():
        results = []
        for query, missing in zip(targets("first"), targets("missing"), strict=True):
            with transaction.atomic(using=pg.ALIAS):
                results.append((query.update(flag=5), missing.update(flag=7), list(flags())))
                transaction.set_rollback(True, using=pg.ALIAS)
            assert list(flags()) == [0, 0, 0]
        return results

    # The generated lookup can match a different row from the join itself.
    expected = exercise()
    second = (1, 0, [0, 5, 0])
    assert expected == [second, (1, 0, [0, 0, 5]), second, second, second, (2, 0, [0, 5, 5])]
    api = BoltAPI()

    @sync_to_async
    def worker():
        with compiled_natively():
            return exercise()

    @api.get("/read")
    async def read():
        assert await worker() == expected
        with compiled_natively():
            for query, missing, result in zip(targets("first"), targets("missing"), expected, strict=True):
                count = await query.aupdate(flag=5)
                empty = await missing.aupdate(flag=7)
                assert (count, empty, [flag async for flag in flags()]) == result
                await records.all().aupdate(flag=0)
            async with async_orm.atomic(pg.ALIAS):
                assert await targets("first")[0].select_for_update().aupdate(flag=5) == 1
                assert [flag async for flag in flags()] == second[2]
        return {"ok": True}

    check(api)


def test_joined_update_exact_alias_and_custom_lookup(records):
    exact = records.alias(pk__in=F("rank")).filter(owner__name="first")
    with pytest.raises(ValueError) as stock:
        exact.update(flag=7)
    api = BoltAPI()
    calls = []

    class RestrictedIn(In):
        def __init__(self, lhs, rhs):
            calls.append(get_ident())
            super().__init__(lhs, rhs)

        def as_sql(self, compiler, connection):
            return "FALSE", ()

    @sync_to_async
    def worker():
        with compiled_natively(), pytest.raises(ValueError) as error:
            exact.update(flag=7)
        assert str(error.value) == str(stock.value)

    @api.get("/read")
    async def read():
        await worker()
        with compiled_natively(), pytest.raises(ValueError) as error:
            await exact.aupdate(flag=7)
        assert str(error.value) == str(stock.value)
        opts = records.model._meta
        for name, field in (("rank", opts.get_field("rank")), ("owner_id", opts.get_field("owner").target_field)):
            calls.clear()
            with register_lookup(field, RestrictedIn):
                target = records.filter(owner__name="first").alias(pk=F(name))
                assert await target.aupdate(flag=7) == 0
            assert len(calls) == 1 and calls[0] != get_ident()
        assert not await records.exclude(flag=0).aexists()
        return {"ok": True}

    check(api)
