"""An expression may issue SQL and add another expression during compilation."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models

from django_bolt import BoltAPI

from ..test_models import Author
from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_select_hook_issues_sql_once_and_changes_the_returned_rows(on_loop):
    api = BoltAPI()
    calls = []
    statements = []

    class SortName(models.Func):
        function = "LOWER"

        def as_sql(self, compiler, connection, **extra):
            calls.append(("order", threading.get_ident()))
            return super().as_sql(compiler, connection, **extra)

    class DisplayName(models.Func):
        function = "UPPER"

        def as_postgresql(self, compiler, connection):
            calls.append(("select", threading.get_ident()))
            with connection.cursor() as cursor:
                cursor.execute("SELECT %s::integer", [1])
                compiler.query.set_limits(low=cursor.fetchone()[0])
            compiler.query.add_ordering(SortName("name"))
            return super().as_sql(compiler, connection)

    def rows():
        return Author.objects.using(pg.ALIAS).annotate(display=DisplayName("name")).values_list("display", flat=True)

    @sync_to_async
    def local():
        def record(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        with connections[pg.ALIAS].execute_wrapper(record):
            return list(rows())

    @api.get("/read")
    async def read():
        assert [name async for name in rows()] == ["BOB", "CY"]
        assert await local() == ["BOB", "CY"]
        assert [event for event, _ in calls] == ["select", "order"] * 2
        assert all(thread != threading.get_ident() for _, thread in calls)
        assert len(statements) == 2
        assert statements[0] == "SELECT %s::integer"
        assert statements[1].endswith(" ASC OFFSET 1")
        return {"ok": True}

    check(api)
