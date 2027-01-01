"""SELECT hooks and result conversion stay with Django's invoking worker."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models

from django_bolt import BoltAPI, _orm_resolved

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_annotated_projection_preserves_field_converters_and_bindings(on_loop, monkeypatch):
    events = []
    statements = []

    class TextSize(models.IntegerField):
        def from_db_value(self, value, expression, connection):
            assert connection is connections[pg.ALIAS]
            assert isinstance(expression, AdjustedLength)
            events.append(("convert", threading.get_ident()))
            return value * 2

    class AdjustedLength(models.Func):
        output_field = TextSize()

        def as_postgresql(self, compiler, connection):
            assert connection is connections[pg.ALIAS]
            events.append(("render", threading.get_ident()))
            sql, params = compiler.compile(self.source_expressions[0])
            return f"CHAR_LENGTH({sql}) + %s", (*params, 2)

        def select_format(self, compiler, sql, params):
            events.append(("format", threading.get_ident()))
            return f"({sql}) * %s", (*params, 3)

    def query():
        return (
            pg._posts()
            .annotate(score=AdjustedLength("title"))
            .filter(title="Loops")
            .values_list("title", "score")
            .order_by("score")
        )

    expected = list(query())
    assert expected == [("Loops", 42)]
    events.clear()
    compile_statement = _orm_resolved.compile_statement

    def record(compiler, **kwargs):
        sql = compile_statement(compiler, **kwargs)
        if sql is not None and kwargs.get("extensions"):
            statements.append(sql)
        return sql

    monkeypatch.setattr(_orm_resolved, "compile_statement", record)

    @sync_to_async
    def select_rows():
        return threading.get_ident(), list(query())

    api = BoltAPI()

    @api.get("/read")
    async def read():
        worker, rows = await select_rows()
        assert rows == expected
        assert worker != threading.get_ident()
        assert events == [("render", worker), ("format", worker), ("convert", worker)]
        assert len(statements) == 1 and tuple(statements[0][1]) == (2, 3, "Loops")
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_worker_hook_keeps_correlated_and_empty_subqueries_native(on_loop):
    events = []

    class Lower(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            events.append((threading.get_ident(), connection))
            return super().as_sql(compiler, connection)

    class Related(models.Exists):
        pass

    def query():
        linked = pg._posts().filter(pk=models.OuterRef("pk"), published=True)
        return (
            pg._posts()
            .annotate(
                normalized=Lower(models.Subquery(linked.values("title")[:1])),
                found=Related(linked),
                missing=Related(linked.none()),
            )
            .values_list("title", "normalized", "found", "missing")
            .order_by("title")
        )

    expected = list(query())
    assert expected == [
        ("Lanes", None, False, False),
        ("Loops", "loops", True, False),
        ("Pools", "pools", True, False),
    ]
    events.clear()

    @sync_to_async
    def select_rows():
        with django_calls() as calls:
            assert list(query()) == expected
        assert calls["SQLCompiler.as_sql"] == 0
        assert events == [(threading.get_ident(), connections[pg.ALIAS])]
        # Explicit inspection outside the worker callback keeps Django's compiler.
        with django_calls() as inspected:
            sql, params = query().query.get_compiler(pg.ALIAS).as_sql()
        assert "LOWER" in sql and params
        assert inspected["SQLCompiler.as_sql"] > 1

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await select_rows()
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_worker_selection_hook_can_restrict_rows_before_dispatch(on_loop):
    calls = []

    class Restricted(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            calls.append(threading.get_ident())
            compiler.query.add_q(models.Q(author__name="Ada"))
            compiler.query.add_ordering("title")
            compiler.query.set_limits(0, 1)
            return super().as_sql(compiler, connection)

    def read_titles():
        return list(pg._posts().order_by().annotate(value=Restricted("title")).values_list("value", flat=True))

    expected = read_titles()
    assert expected == ["lanes"]
    calls.clear()

    @sync_to_async
    def select_rows():
        with django_calls() as observed:
            assert read_titles() == expected
        assert observed["SQLCompiler.as_sql"] == 0
        assert calls == [threading.get_ident()]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await select_rows()
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_nested_worker_hooks_use_their_own_aliases_and_compilers(on_loop):
    events = []

    class Upper(models.Func):
        function = "UPPER"

        def as_postgresql(self, compiler, connection):
            events.append(("inner", compiler, connection))
            assert compiler.query.subquery is True
            return super().as_sql(compiler, connection)

    class Lower(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            events.append(("outer", compiler, connection))
            return super().as_sql(compiler, connection)

    def select():
        linked = (
            pg._posts()
            .filter(pk=models.OuterRef("pk"), published=True)
            .annotate(formatted=Upper("title"))
            .values("formatted")[:1]
        )
        return list(
            pg._posts().annotate(value=Lower(models.Subquery(linked))).order_by("title").values_list("value", flat=True)
        )

    expected = select()
    assert expected == [None, "loops", "pools"]
    events.clear()

    @sync_to_async
    def select_rows():
        with django_calls() as calls:
            assert select() == expected
        assert calls["SQLCompiler.as_sql"] == 0
        assert [name for name, *_ in events] == ["outer", "inner"]
        assert events[0][1] is not events[1][1]
        assert events[0][2] is events[1][2] is connections[pg.ALIAS]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await select_rows()
        return {"ok": True}

    check(api)
