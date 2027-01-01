"""A default ordering adds a hidden grouping key to a DISTINCT query."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.db.models import Count, F

from django_bolt import BoltAPI
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_distinct_grouping_and_empty_alias_on_postgresql(on_loop):
    # Both published posts share one value of the default ordering column.
    pg._posts().filter(published=True).update(created_at=datetime(2025, 3, 4, tzinfo=UTC))

    def grouped():
        return pg._posts().values("published").annotate(n=Count("pk")).distinct().filter(n__gt=1)

    def untitled():
        return pg._posts().values(**{"": F("title")}).order_by("title")

    cases = [
        (factory, list(factory()), factory().query.get_compiler(pg.ALIAS).as_sql()) for factory in (grouped, untitled)
    ]
    assert cases[0][1] == [{"published": True, "n": 2}]
    assert [row[""] for row in cases[1][1]] == ["Lanes", "Loops", "Pools"]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for factory, expected, statement in cases:
            assert compile_statement(factory().query.get_compiler(pg.ALIAS)) == statement
            assert [row async for row in factory()] == expected
        return {"ok": True}

    check(api)
