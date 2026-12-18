"""Iterator row conversion must use the connection belonging to the executing thread."""

from __future__ import annotations

import threading

import pytest
from django.db import connections

from django_bolt import BoltAPI

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize(
    ("on_loop", "buffered"),
    [({}, False), ({"server_side_binding": True}, True)],
    indirect=["on_loop"],
    ids=["portal", "buffered"],
)
@pytest.mark.parametrize("projected", [False, True])
def test_iterator_converter_reads_from_its_own_connection(on_loop, monkeypatch, buffered, projected):
    monkeypatch.setitem(connections.settings[pg.ALIAS], "DISABLE_SERVER_SIDE_CURSORS", buffered)
    converted = []

    def load_database(self, value, expression, connection):
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            database = cursor.fetchone()[0]
        assert connection is connections[pg.ALIAS]
        converted.append(threading.get_ident())
        return database

    monkeypatch.setattr(pg.ThreadNameField, "from_db_value", load_database)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = pg._probes().order_by("pk")
        if projected:
            rows = rows.values_list("label", "built_on")
        results = [row if projected else (row.label, row.built_on) async for row in rows.aiterator(chunk_size=1)]
        assert results == [(label, on_loop.params["dbname"]) for label in ("a", "b")]
        assert len(converted) == 2
        assert threading.get_ident() not in converted
        return {"ok": True}

    check(api)
