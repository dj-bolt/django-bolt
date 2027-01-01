"""Execute scalar and array queries in writes, including Django's empty-set cases."""

from __future__ import annotations

import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import IntegerRangeField
from django.contrib.postgres.fields.ranges import RangeBoundary
from django.contrib.postgres.search import SearchVector
from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.models import Exists, Value
from django.test import override_settings

from django_bolt import BoltAPI, async_orm

from ..test_orm_resolved_insert_operands import Source, Target
from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_subquery_values_and_generated_columns_survive_real_writes(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Source)
        editor.create_model(Target)
    source = Source.objects.using(pg.ALIAS).order_by("number")
    source.bulk_create([Source(number=4), Source(number=2)])
    target = Target.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for empty in (source.none(), source.filter(pk__in=[])):
            with pytest.raises(EmptyResultSet):
                await target.acreate(number=empty.values("number")[:1])
        assert await target.acount() == 0

        # A subquery with no matching rows returns SQL NULL, and the
        # generated column follows the same NULL propagation.
        missing = source.filter(number=-1)
        row = await target.acreate(number=missing.values("number")[:1], flag=~Exists(missing))
        stored = await target.aget(pk=row.pk)
        assert (stored.number, stored.following, stored.flag) == (None, None, True)

        numbers = source.exclude(pk__in=[]).values("number")
        first, second = await target.abulk_create(
            [
                Target(
                    number=numbers[:1],
                    numbers=ArraySubquery(numbers),
                    span=models.Func(
                        Value(1), Value(4), RangeBoundary(), function="INT4RANGE", output_field=IntegerRangeField()
                    ),
                    document=SearchVector(Value("red"), config="simple") + SearchVector(Value("blue"), config="simple"),
                ),
                Target(number=20),
            ]
        )
        assert (first.following, second.following) == (3, 21)
        stored = await target.aget(pk=first.pk)
        assert (stored.number, stored.numbers) == (2, [2, 4])
        assert (stored.span.lower, stored.span.upper) == (1, 4)
        assert "red" in stored.document and "blue" in stored.document
        assert await target.aupdate(flag=models.Q(number__in=[])) == 0
        assert (await target.aget(pk=row.pk)).flag is True
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
