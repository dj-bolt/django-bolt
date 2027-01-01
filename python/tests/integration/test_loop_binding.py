"""Check on-loop parameter binding against Django's PostgreSQL cursor."""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from django.db import DataError, ProgrammingError, connections
from django.db.backends.signals import connection_created
from psycopg.types.string import StrDumperUnknown

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres
both_bindings = pytest.mark.parametrize(
    "on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True
)


@contextmanager
def query_conversions():
    """Count psycopg's Python placeholder conversions in this worker only."""
    converted = []
    codes = {cls._query_cls.convert.__code__ for cls in (psycopg.Cursor, psycopg.ClientCursor)}

    def watch(frame, event, _):
        if event == "call" and frame.f_code in codes:
            converted.append(frame.f_code)

    previous = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield converted
    finally:
        sys.setprofile(previous)


@both_bindings
def test_loop_uses_the_same_sql_and_values_as_psycopg_without_python_placeholder_conversion(on_loop):
    api = BoltAPI()
    sql = (
        "SELECT current_query(), %s::text, %s::bigint, %s::boolean, %s::text, %s::date, "
        "%s::numeric, %s::bytea, 18 %% %s, '%%%%'::text, '世界'::text"
    )
    cases = [
        ("a' OR TRUE -- %s\\", -50000, True, None, date(2020, 7, 1), Decimal("5.6"), b"\0\x01", 7),
        ("🐟 %t %(x)s", 4, False, "yes", date(2024, 9, 1), Decimal("-2"), b"", 2),
    ]
    expected = []
    with connections[pg.ALIAS].cursor() as cursor:
        for values in cases:
            cursor.execute(sql, values)
            expected.append(cursor.fetchall())

    @api.get("/bind")
    async def bind():
        authors = Author.objects.using(pg.ALIAS)
        ada = await authors.aget(name="Ada")
        with query_conversions() as converted:
            for values, rows in zip(cases, expected, strict=True):
                assert await async_orm.fetch(pg.ALIAS, sql, values) == rows
            assert await authors.aget(pk=ada.pk) == ada
            assert await authors.aget(name="Bob") != ada
            assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        return {"conversions": len(converted)}

    with TestClient(api) as client:
        response = client.get("/bind")
        assert response.status_code == 200, response.text
        assert response.json() == {"conversions": 0}


@both_bindings
def test_adapters_run_once_and_only_after_validating_the_entire_layout(on_loop):
    api = BoltAPI()
    dumps = []

    class Text(StrDumperUnknown):
        def dump(self, obj):
            dumps.append(obj)
            return super().dump("bound:" + obj)

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_dumper(str, Text)

    @api.get("/adapters")
    async def adapters():
        assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        dumps.clear()
        with query_conversions() as converted:
            assert await async_orm.fetch(pg.ALIAS, "SELECT %s::text", ("a'b",)) == [("bound:a'b",)]
            assert dumps == ["a'b"]
            with pytest.raises(DataError, match="NUL"):
                await async_orm.fetch(pg.ALIAS, "SELECT %s::text", ("\0",))
            assert dumps == ["a'b", "\0"]
        with pytest.raises(ProgrammingError, match="placeholder"):
            await async_orm.fetch(pg.ALIAS, "SELECT %s, %s", ("unused",))
        with pytest.raises(ProgrammingError, match="placeholder"):
            await async_orm.fetch(pg.ALIAS, "SELECT %s, %x", ("unused", 2))
        assert dumps == ["a'b", "\0"]
        assert await async_orm.fetch(pg.ALIAS, "SELECT %(text)s::text", {"text": "two"}) == [("bound:two",)]
        assert await async_orm.fetch(pg.ALIAS, "SELECT %s::text, %t::text", ("three", "four")) == [
            ("bound:three", "bound:four")
        ]
        assert dumps == ["a'b", "\0", "two", "three", "four"]
        return {"conversions": len(converted)}

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/adapters")
            assert response.status_code == 200, response.text
            assert response.json() == {"conversions": 0}
    finally:
        connection_created.disconnect(install)


@both_bindings
def test_cursor_selected_by_connection_receiver_keeps_its_parameter_hook(on_loop):
    api = BoltAPI()
    sql = "SELECT %s::int"
    calls = []

    def install(connection, **kwargs):
        if connection.alias != pg.ALIAS:
            return
        db = connection.connection

        class Custom(db.cursor_factory):
            def _convert_query(self, query, params=None):
                if query == sql:
                    calls.append(params)
                    params = (params[0] + 3,)
                return super()._convert_query(query, params)

        db.cursor_factory = Custom

    @api.get("/custom")
    async def custom():
        return {"rows": await async_orm.fetch(pg.ALIAS, sql, (4,))}

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/custom")
            assert response.status_code == 200, response.text
            assert response.json() == {"rows": [[7]]}
            assert calls == [(4,)]
    finally:
        connection_created.disconnect(install)


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
@pytest.mark.parametrize("view", [False, True])
def test_binary_parameters_keep_the_bytes_each_adapter_returned(on_loop, monkeypatch, view):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()
    scratch = bytearray(3)
    dumped = []

    class Reusing(psycopg.adapt.Dumper):
        oid = 17  # bytea
        format = psycopg.pq.Format.BINARY

        def dump(self, obj):
            if not obj:
                return b""
            dumped.append(obj)
            scratch[:] = obj
            return memoryview(scratch) if view else scratch

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_dumper(bytes, Reusing)

    @api.get("/buffers")
    async def buffers():
        async def read(i):
            value = bytes([0, i, 255])
            sql = "SELECT %s::bytea, %s::bytea, %s::bytea, %s::text, %s::text"
            params = (value, b"", None, "", None)
            assert await async_orm.fetch(pg.ALIAS, sql, params) == [params]

        await asyncio.gather(*(read(i) for i in range(32)))
        assert sorted(dumped) == [bytes([0, i, 255]) for i in range(32)]
        return {"count": len(dumped)}

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/buffers")
            assert response.status_code == 200, response.text
            assert response.json() == {"count": 32}
    finally:
        connection_created.disconnect(install)


def test_client_binding_preserves_utf8_error_details_from_custom_quoting(on_loop):
    api = BoltAPI()
    sql = "SELECT %s::text"
    invalid = {"start": b"'\x80'", "continuation": b"'\xc2'"}

    class InvalidQuote(StrDumperUnknown):
        def quote(self, obj):
            return invalid[obj]

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_dumper(str, InvalidQuote)

    expected = {}
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.adapters.register_dumper(str, InvalidQuote)
        for value in invalid:
            with pytest.raises(UnicodeDecodeError) as error:
                cursor.mogrify(sql, (value,))
            expected[value] = error.value.args

    @api.get("/malformed")
    async def malformed():
        matches = {}
        for value in invalid:
            with pytest.raises(UnicodeDecodeError) as error:
                await async_orm.fetch(pg.ALIAS, sql, (value,))
            matches[value] = error.value.args == expected[value]
        assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        return matches

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/malformed")
            assert response.status_code == 200, response.text
            assert response.json() == dict.fromkeys(invalid, True)
    finally:
        connection_created.disconnect(install)
