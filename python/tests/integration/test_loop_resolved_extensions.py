"""Worker-side application SQL and on-loop PostgreSQL dispatch."""

from __future__ import annotations

import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.backends.utils import CursorWrapper

from django_bolt import BoltAPI, _orm_resolved, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("uses_cursor", [False, True], ids=["sql-only", "session-bound"])
def test_lookup_uses_worker_and_dispatches_native_select_once(on_loop, monkeypatch, uses_cursor):
    api = BoltAPI()
    hooks = []
    compiled = []
    sent = []
    executed = []

    class IsTitle(models.Lookup):
        lookup_name = "is_title"

        def as_postgresql(self, compiler, connection):
            assert type(compiler) is SQLCompiler
            assert connection is connections[pg.ALIAS]
            value = None
            if uses_cursor:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 7")
                    value = cursor.fetchone()[0]
            hooks.append((threading.get_ident(), value))
            column, params = self.process_lhs(compiler, connection)
            value, args = self.process_rhs(compiler, connection)
            return f"LOWER({column}) = LOWER({value})", (*params, *args)

    compile_sql = _orm_resolved.compile_statement
    execute = async_orm._Statement.execute
    cursor_execute = CursorWrapper.execute

    def observe(cursor, sql, params=None):
        if compiled and cursor.db.alias == pg.ALIAS and asyncio._get_running_loop() is None:
            executed.append((threading.get_ident(), sql))
        return cursor_execute(cursor, sql, params)

    def record(compiler, **kwargs):
        result = compile_sql(compiler, **kwargs)
        if result is not None and kwargs.get("extensions"):
            compiled.append((threading.get_ident(), result[0]))
        return result

    def submit(statement, sql, params=None):
        sent.append((asyncio.get_running_loop(), sql))
        execute(statement, sql, params)

    monkeypatch.setattr(CursorWrapper, "execute", observe)
    monkeypatch.setattr(_orm_resolved, "compile_statement", record)
    monkeypatch.setattr(async_orm._Statement, "execute", submit)

    @sync_to_async
    def work():
        qs = pg._posts().filter(IsTitle(models.F("title"), "LOOPS")).values_list("title", flat=True)
        return threading.get_ident(), list(qs)

    @api.get("/lookup")
    async def lookup():
        worker, names = await work()
        assert names == ["Loops"]
        assert worker != threading.get_ident()
        assert hooks == [(worker, 7 if uses_cursor else None)]
        assert len(compiled) == len(sent) + len(executed) == 1
        assert compiled[0][0] == worker
        if uses_cursor:
            assert executed[0][0] == worker
            assert executed[0][1] is compiled[0][1]
        else:
            assert sent[0][0] is asyncio.get_running_loop()
            assert compiled[0][1] is sent[0][1]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/lookup")
        assert response.status_code == 200, response.text
