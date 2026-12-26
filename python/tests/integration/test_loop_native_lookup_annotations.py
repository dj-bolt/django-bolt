"""Compare projected lookup expressions with Django on PostgreSQL."""

from __future__ import annotations

import pytest
from django.db import connections
from django.db.models import BooleanField, Count, F, IntegerField, Value
from django.db.models.lookups import Exact, GreaterThan, GreaterThanOrEqual, LessThan, LessThanOrEqual, Lookup

from django_bolt import BoltAPI, _orm_native

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_native_aggregates import Sample, samples  # noqa: F401

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.usefixtures("samples"),
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def projected():
    return (
        Sample.objects.using(pg.ALIAS)
        .annotate(
            same=Exact(F("score"), 2),
            above=GreaterThan(F("score"), F("pk")),
            literal=GreaterThan(4, F("score")),
            explicit=LessThanOrEqual(F("score"), Value(5)),
            variable=GreaterThanOrEqual(F("score"), 2.5),
            constant=LessThan(Value(2), Value(3)),
            bound=GreaterThan(F("units"), -1),
        )
        .order_by("pk")
        .values_list("score", "same", "above", "literal", "explicit", "variable", "constant", "bound")
    )


def test_projected_comparisons_preserve_nulls_types_and_sql(on_loop, loop_selects):
    qs = projected()
    statement = qs.query.get_compiler(using=pg.ALIAS).as_sql()
    expected = list(qs)
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = projected()
            compiled = _orm_native.compile_select(rows, connections[pg.ALIAS], "all")
            assert compiled is not None
            assert compiled[:2] == statement
            assert tuple(map(type, compiled[1])) == tuple(map(type, statement[1]))
            actual = [row async for row in rows]
            assert actual == expected
            assert actual[3] == (None, None, None, None, None, None, True, True)
            assert all(type(v) is bool for row in actual for v in row[1:] if v is not None)
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            posts = pg._posts().annotate(match=Exact(F("pk"), F("author__pk"))).order_by("pk")
            assert [p.match async for p in posts] == [True, False, False]
        assert not calls, calls
        assert projected().query.get_compiler(using=pg.ALIAS).as_sql() == statement
        return {"ok": True}

    check(api)


def test_comparison_snapshot_and_fallback_preserve_django_semantics(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        values = Sample.objects.using(pg.ALIAS).order_by("pk")
        condition = GreaterThan(F("score"), 2)
        rows = values.annotate(high=condition).values_list("high", flat=True)
        assert _orm_native.is_plan(rows)
        condition.lhs.name = "units"
        condition.rhs.value = -1
        assert [x async for x in rows] == [False, False, True, None, True]
        assert [x async for x in rows.filter(high=True)] == [True, True]
        groups = values.order_by().annotate(high=GreaterThan(F("score"), 5)).values("high").annotate(n=Count("*"))
        assert {r["high"]: r["n"] async for r in groups} == {False: 2, True: 2, None: 1}
        for expression in (GreaterThan(F("score"), 1 << 40), Exact(F("score"), None)):
            assert not _orm_native.is_plan(values.annotate(result=expression))
        for expression in (
            GreaterThan(F("score"), Value(2, output_field=IntegerField())),
            Exact(F("label"), "red"),
        ):
            assert _orm_native.is_plan(values.annotate(result=expression))
        return {"ok": True}

    check(api)


def test_comparison_annotations_recheck_live_hooks(on_loop, monkeypatch):
    api = BoltAPI()

    def hook(*args, **kwargs):
        raise AssertionError("The inspection called an application hook.")

    @api.get("/read")
    async def read():
        values = Sample.objects.using(pg.ALIAS)
        wrapper = connections[pg.ALIAS]
        planned = values.annotate(passed=GreaterThan(F("score"), 1))
        assert _orm_native.compile_select(planned, wrapper, "all") is not None
        for owner, name in (
            (GreaterThan, "as_postgresql"),
            (GreaterThan, "process_rhs"),
            (GreaterThan, "bilateral_transforms"),
            (Lookup, "resolve_expression"),
            (BooleanField, "from_db_value"),
            (IntegerField, "get_db_prep_value"),
            (Sample._meta.get_field("score"), "get_col"),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, property(hook) if name == "bilateral_transforms" else hook, raising=False)
                assert _orm_native.compile_select(planned, wrapper, "all") is None
        with monkeypatch.context() as patch:
            patch.setitem(wrapper.operators, "gt", "<= %s")
            assert _orm_native.compile_select(planned, wrapper, "all") is None
        altered = GreaterThan(F("score"), 1)
        altered.as_postgresql = hook
        assert not _orm_native.is_plan(values.annotate(passed=altered))
        return {"ok": True}

    check(api)
