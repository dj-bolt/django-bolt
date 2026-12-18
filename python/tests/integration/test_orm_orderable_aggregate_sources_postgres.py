"""PostgreSQL must see a typed constant when Django elides the entire aggregate."""

from __future__ import annotations

import django
import pytest
from django.contrib.postgres.aggregates import ArrayAgg, JSONBAgg
from django.db.models import Q, Subquery

from django_bolt import BoltAPI

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_ordered_aggregate_elision_and_typed_subquery(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        posts = pg._posts().order_by()
        groups = posts.values("published").order_by("published")
        flags = groups.annotate(flags=ArrayAgg(~Q(pk__in=[]))).values_list("published", "flags")
        expected = [(False, True), (True, True)] if django.VERSION < (6, 0) else [(False, [True]), (True, [True, True])]
        assert [row async for row in flags] == expected

        # PostgreSQL cannot resolve ARRAY_AGG(NULL) or JSONB_AGG(NULL).
        # Django 5.2 skips both calls for an empty source. Later releases
        # require a typed subquery to aggregate missing values.
        child = posts.none() if django.VERSION < (6, 0) else posts.filter(pk=-1)
        titles = Subquery(child.values("title")[:1])
        stats = groups.annotate(items=ArrayAgg(titles), data=JSONBAgg(titles)).values_list("items", "data")
        expected = (
            [(None, None), (None, None)]
            if django.VERSION < (6, 0)
            else [
                ([None], [None]),
                ([None, None], [None, None]),
            ]
        )
        assert [row async for row in stats] == expected
        assert len(loop_selects) == 2
        return {"ok": True}

    check(api)
