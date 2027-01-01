"""Compare PostgreSQL date, time, and timestamp differences with Django."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import models
from django.db.models import F, Value
from django.db.models.functions import TruncDate, TruncTime

from django_bolt import BoltAPI
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_temporal_subtraction_durations(on_loop):
    delta = timedelta(days=12, seconds=3, microseconds=456789)
    pg._posts().update(updated_at=F("created_at") + delta)

    def query():
        return (
            pg._posts()
            .annotate(
                elapsed=F("updated_at") - F("created_at"),
                days=TruncDate("updated_at") - TruncDate("created_at"),
                clock=TruncTime("updated_at") - TruncTime("created_at"),
                missing=F("created_at") - Value(None, output_field=models.DateTimeField()),
            )
            .filter(elapsed__gte=delta)
            .values_list("elapsed", "days", "clock", "missing")
            .order_by("pk")
        )

    expected = list(query())
    assert expected and all(elapsed == delta and missing is None for elapsed, _, _, missing in expected)
    statement = query().query.get_compiler(pg.ALIAS).as_sql()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_statement(query().query.get_compiler(pg.ALIAS)) == statement
        assert [row async for row in query()] == expected
        return {"ok": True}

    check(api)
