"""Application SQL hooks may change clauses that Django resolves later."""

from __future__ import annotations

import asyncio

import pytest
from django.db import NotSupportedError, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import Coalesce
from django.test.utils import register_lookup

from django_bolt import _orm_native
from django_bolt._orm_intercept import _Execution
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}, "TIME_ZONE": None})


@pytest.mark.parametrize("kind", ["direct", "nested", "transform", "alias", "select_format", "failure"])
def test_new_ordering_runs_on_the_same_compiler_once(postgres, kind):
    events = []

    class Magnitude(models.Transform):
        function = "ABS"
        lookup_name = "magnitude"
        output_field = models.IntegerField()

        def as_postgresql(self, compiler, connection):
            events.append(("order", compiler.col_count))
            if kind == "failure":
                raise ValueError("late ordering failed")
            sql, params = super().as_sql(compiler, connection)
            return f"({sql} + %s)", [*params, 2]

    def change(query):
        query.set_limits(low=1)
        if kind == "transform":
            query.add_ordering("size__magnitude")
        elif kind == "nested":
            query.add_ordering(Coalesce(Magnitude("size"), 0).desc(nulls_last=True))
        elif kind == "alias":
            query.add_annotation(Magnitude("size"), "basis", select=False)
            query.add_ordering("basis")
        else:
            query.add_ordering(Magnitude("size"))

    class Score(models.Func):
        function = "ABS"

        def as_postgresql(self, compiler, connection):
            events.append(("select", compiler.select is None))
            if kind != "select_format":
                change(compiler.query)
            return super().as_sql(compiler, connection)

        def select_format(self, compiler, sql, params):
            if kind == "select_format":
                change(compiler.query)
            return sql, params

    def compiler():
        rows = Item.objects.order_by().annotate(score=Score("size")).values("score")
        return rows.query.get_compiler(connection=postgres)

    with register_lookup(models.IntegerField, Magnitude):
        stock = compiler()
        if kind == "failure":
            with pytest.raises(ValueError, match="late ordering failed"):
                stock.as_sql()
        else:
            expected = stock.as_sql()
        assert events == [("select", True), ("order", 1)]
        events.clear()
        native = compiler()
        assert compile_statement(native) is None
        assert not events
        if kind == "failure":
            with pytest.raises(ValueError, match="late ordering failed"):
                _Execution(native, False, local=True).as_sql()
        else:
            assert compile_statement(native, extensions=True) == expected
        assert events == [("select", True), ("order", 1)]
        assert native.query.low_mark == stock.query.low_mark == 1
        assert native.query.alias_refcount == stock.query.alias_refcount
        assert postgres.connection is None


def test_live_hook_never_retries_after_an_unsupported_change(postgres):
    events = []

    class LateLock(models.Func):
        function = "ABS"

        def as_sql(self, compiler, connection, **kwargs):
            events.append("lock")
            compiler.query.select_for_update = True
            return super().as_sql(compiler, connection, **kwargs)

    rows = Item.objects.annotate(score=LateLock("size"))
    compiler = rows.query.get_compiler(connection=postgres)

    async def check_loop():
        assert compile_statement(compiler, extensions=True) is None

    asyncio.run(check_loop())
    assert events == []
    with pytest.raises(NotSupportedError, match="SELECT hook"):
        _Execution(compiler, False, local=True).as_sql()
    assert events == ["lock"]
    assert postgres.connection is None
