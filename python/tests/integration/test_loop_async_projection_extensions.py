"""Direct async reads must not probe application SQL callbacks on the loop."""

from __future__ import annotations

import threading

import pytest
from django.core.exceptions import SynchronousOnlyOperation
from django.db import connections, models

from django_bolt import BoltAPI, _orm_resolved

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("terminal", ["get", "list", "iterator", "summary"])
def test_async_expression_is_evaluated_once_on_its_owner(on_loop, monkeypatch, terminal):
    calls = []
    compiled = []
    renderer = _orm_resolved.compile_statement

    def record(compiler, **kwargs):
        result = renderer(compiler, **kwargs)
        if result is not None and kwargs.get("extensions"):
            compiled.append(threading.get_ident())
        return result

    monkeypatch.setattr(_orm_resolved, "compile_statement", record)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        loop = threading.get_ident()

        class Upper(models.Func):
            function = "UPPER"

            def as_postgresql(self, compiler, connection):
                calls.append(threading.get_ident())
                if calls[-1] == loop:
                    raise SynchronousOnlyOperation("SQL hook needs a synchronous Django connection")
                assert connection is connections[pg.ALIAS]
                return super().as_sql(compiler, connection)

        qs = pg._posts().filter(title="Loops").annotate(key=Upper("title"))
        if terminal == "get":
            assert (await qs.aget()).key == "LOOPS"
        elif terminal == "summary":
            assert await qs.aaggregate(keymax=models.Max("key")) == {"keymax": "LOOPS"}
        elif terminal == "iterator":
            assert [obj.key async for obj in qs.aiterator(chunk_size=1)] == ["LOOPS"]
        else:
            assert [obj.key async for obj in qs] == ["LOOPS"]
            assert [obj.key async for obj in qs] == ["LOOPS"]
        assert len(calls) == 1 and calls[0] != loop
        assert compiled == calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_converter_can_read_the_owning_connection_without_reissuing_the_query(on_loop, loop_selects):
    api = BoltAPI()
    converted = []

    class CustomField(models.CharField):
        def from_db_value(self, value, expression, connection):
            assert connection is connections[pg.ALIAS]
            converted.append((value, threading.get_ident()))
            connection.ensure_connection()
            return value.lower()

    @api.get("/read")
    async def read():
        qs = pg._posts().filter(title="Loops").annotate(extra=models.Value("ONCE", output_field=CustomField()))
        assert (await qs.aget()).extra == "once"
        assert len(converted) == 1
        assert converted[0][0] == "ONCE"
        assert converted[0][1] != threading.get_ident()
        assert len(loop_selects) == 1
        return {"ok": True}

    check(api)


def test_plain_values_projection_does_not_need_a_compiler_worker(on_loop, monkeypatch):
    calls = []
    render = _orm_resolved.compile_statement

    def record(compiler, **kwargs):
        result = render(compiler, **kwargs)
        if result is not None:
            calls.append(threading.get_ident())
        return result

    monkeypatch.setattr(_orm_resolved, "compile_statement", record)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = pg._probes().order_by("id").values_list("label", "built_on")
        thread = threading.current_thread()
        assert [row async for row in rows] == [("a", thread.name), ("b", thread.name)]
        assert calls == [thread.ident]
        return {"ok": True}

    check(api)
