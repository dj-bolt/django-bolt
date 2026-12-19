"""Check loop decoding against Django's PostgreSQL cursor."""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from contextvars import ContextVar

import psycopg
import pytest
from django.db import DataError, connections
from django.db.backends.signals import connection_created

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@contextmanager
def native_batches(*, with_oids=False):
    """Record whether each delivered batch still needs psycopg's loaders."""
    batches = []
    fetchall = async_orm._Statement.fetchall.__code__

    def trace(frame, event, arg):
        if event == "call" and frame.f_code is fetchall:
            oids = frame.f_locals["self"].result[0]
            batches.append(oids if with_oids else oids is None)

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        yield batches
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_stock_text_and_oid_columns_decode_on_loop(on_loop):
    sql = """
        SELECT i, jsonb_build_object('猫', i), '2001:db8::123'::inet, '10.0.0.0/8'::cidr,
               'λ'::name, 'Z'::"char", 'x'::char(4), '4294967295'::oid,
               NULL::jsonb, CASE WHEN i > 1 THEN '🦀'::text END
        FROM generate_series(1, 4) i
    """
    wide = "SELECT " + ", ".join(f"{i}::oid" for i in range(32))
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(sql)
        expected = cursor.fetchall()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with native_batches() as batches:
            assert await async_orm.fetch(pg.ALIAS, sql, None) == expected
            assert await async_orm.fetch(pg.ALIAS, sql + " LIMIT 0", None) == []
            assert await async_orm.fetch(pg.ALIAS, wide, None) == [tuple(range(32))]
        assert batches == [True, True, True]
        return {"ok": True}

    check(api)


def test_custom_jsonb_and_timezone_loaders_keep_psycopg_results(on_loop):
    seen = []

    class CustomJSON(psycopg.adapt.Loader):
        def load(self, data):
            seen.append(bytes(data))
            return {"custom": len(data)}

    class CustomBinary(psycopg.adapt.Loader):
        def load(self, data):
            return "custom binary"

    def install(sender, connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_loader("jsonb", CustomJSON)
            connection.connection.adapters.register_loader("bytea", CustomBinary)

    sql = "SELECT '2000-02-29 01:02:03.123456+00'::timestamptz, 'café'::text"
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(sql)
        expected = cursor.fetchall()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with native_batches() as batches:
            rows = await async_orm.fetch(pg.ALIAS, "SELECT 3::oid, 'true'::jsonb, NULL::jsonb", None)
            assert rows == [(3, {"custom": 4}, None)]
            assert await async_orm.fetch(pg.ALIAS, "SELECT 'abc'::bytea", None) == [("custom binary",)]
            assert await async_orm.fetch(pg.ALIAS, sql, None) == expected
            assert await async_orm.fetch(pg.ALIAS, "SELECT '127.0.0.1'::inet", None) == [("127.0.0.1",)]
        assert batches == [False, False, False, True]
        return {"ok": True}

    connection_created.connect(install)
    try:
        check(api)
        assert seen == [b"true"]
    finally:
        connection_created.disconnect(install)


def test_text_loader_obeys_connection_encoding(on_loop):
    def latin1(sender, connection, **kwargs):
        if connection.alias == pg.ALIAS:
            with connection.cursor() as cursor:
                cursor.execute("SET client_encoding TO LATIN1")

    api = BoltAPI()

    @api.get("/read")
    async def read():
        # These Latin-1 bytes also form valid UTF-8 with a different meaning.
        sql = "SELECT (chr(195) || chr(169))::name, '10.0.0.0/8'::cidr"
        with native_batches() as batches:
            assert await async_orm.fetch(pg.ALIAS, sql, None) == [("\xc3\xa9", "10.0.0.0/8")]
            assert await async_orm.fetch(pg.ALIAS, "SELECT 1::oid", None) == [(1,)]
        assert batches == [False, True]
        return {"ok": True}

    connection_created.connect(latin1)
    try:
        check(api)
    finally:
        connection_created.disconnect(latin1)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_a_change_of_client_encoding_applies_to_input_and_output(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # Use one session. These two Latin-1 bytes also form a valid UTF-8 character.
        async with async_orm.transaction(pg.ALIAS) as tx:
            assert await tx.fetch("SELECT 'abc'::name") == [("abc",)]
            await tx.fetch("SELECT set_config('client_encoding', 'LATIN1', true)")
            assert await tx.fetch("SELECT (chr(195) || chr(169))::name") == [("\xc3\xa9",)]
            assert await tx.fetch("SELECT %s::text, 'élève'::name", ("café",)) == [("café", "élève")]
            await tx.fetch("SELECT set_config('client_encoding', 'UTF8', true)")
            assert await tx.fetch("SELECT %s::text, '猫'::name", ("café",)) == [("café", "猫")]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_database_error_uses_the_current_client_encoding(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # Commit the encoding change. A failed transaction rolls a local change back
        # before psycopg decodes the server error.
        await async_orm.fetch(pg.ALIAS, "SELECT set_config('client_encoding', 'LATIN1', false)", None)
        with pytest.raises(DataError, match="élève"):
            await async_orm.fetch(pg.ALIAS, "SELECT (chr(233) || 'l' || chr(232) || 've')::int", None)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"options": "-c bytea_output=escape"}], indirect=True)
def test_binary_columns_decode_both_postgres_text_formats(on_loop):
    data = bytes(range(256)) + b"\\xF0"
    sql = "SELECT %s::bytea, 5::int, ''::bytea, NULL::bytea"
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(sql, (data,))
        expected = cursor.fetchall()
    assert expected == [(data, 5, b"", None)]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with native_batches() as batches:
            assert await async_orm.fetch(pg.ALIAS, sql, (data,)) == expected
        assert batches == [True]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_mixed_rows_leave_only_remaining_columns_to_psycopg(on_loop):
    sql = """
        SELECT i, i * 1.235, i::text, TRUE, md5(i::text)::uuid, i::bigint,
               '猫'::varchar, NULL::int, i::float8, 'a'::bytea,
               CASE WHEN i > 1 THEN '2000-02-29 01:02:03.123456+05'::timestamptz END
        FROM generate_series(1, 32) i
    """
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(sql)
        expected = cursor.fetchall()
        fallback = tuple(cursor.description[i].type_code for i in (1, 4, 10))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with native_batches(with_oids=True) as batches:
            rows = await async_orm.fetch(pg.ALIAS, sql, None)
            assert rows == expected
            assert rows[1][-1].tzinfo == expected[1][-1].tzinfo
            # Change the projection. The same cached loaders can serve raw and mixed rows.
            plain = "SELECT 1.235::numeric, md5('1')::uuid, NULL::timestamptz"
            assert await async_orm.fetch(pg.ALIAS, plain, None) == [(expected[0][1], expected[0][4], None)]
            assert await async_orm.fetch(pg.ALIAS, sql, None) == expected
        assert batches == [fallback, fallback, fallback]
        return {"ok": True}

    check(api)


def test_mixed_custom_loaders_run_in_task_and_stop_at_first_error(on_loop):
    context = ContextVar("loader_request")
    seen = []

    class CustomSmallInt(psycopg.adapt.Loader):
        def load(self, data):
            task, error = context.get()
            assert asyncio.current_task() is task
            value = int(data)
            seen.append(value)
            if value == -3 and error is not None:
                raise error
            return ("custom", value)

    def install(sender, connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_loader("int2", CustomSmallInt)

    sql = """
        SELECT i::smallint, i, i::text, FALSE, i::bigint, ''::varchar, NULL::int,
               CASE WHEN i <> 2 THEN -i::smallint END, i::float8
        FROM generate_series(1, 32) i
    """
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with native_batches(with_oids=True) as batches:
            for error, expected in ((psycopg.DataError, DataError), (asyncio.CancelledError, asyncio.CancelledError)):
                context.set((asyncio.current_task(), error("bad smallint")))
                with pytest.raises(expected, match="bad smallint"):
                    await async_orm.fetch(pg.ALIAS, sql, None)
                assert seen == [1, -1, 2, 3, -3]
                seen.clear()
            context.set((asyncio.current_task(), None))
            rows = await async_orm.fetch(pg.ALIAS, sql, None)
            assert rows[1] == (("custom", 2), 2, "2", False, 2, "", None, None, 2.0)
            assert seen == [v for i in range(1, 33) for v in (i, -i) if v != -2]
        assert batches == [(21, 21)] * 3
        return {"ok": True}

    connection_created.connect(install)
    try:
        check(api)
    finally:
        connection_created.disconnect(install)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_dumper_can_install_a_result_loader_during_parameter_adaptation(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "2")

    class Label(psycopg.adapt.Loader):
        def load(self, data):
            return self.label, bytes(data).decode()

    class First(Label):
        label = "first"

    class Second(Label):
        label = "second"

    class Switch(psycopg.types.string.StrDumperUnknown):
        def __init__(self, cls, context):
            super().__init__(cls, context)
            self.adapters = context.adapters

        def dump(self, obj):
            self.adapters.register_loader("jsonb", First if obj == "first" else Second)
            return super().dump(obj)

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_dumper(str, Switch)

    sql = """
        SELECT i, %s::text, jsonb_build_array(i), i::numeric, TRUE, i::oid, i::bigint
        FROM generate_series(1, 8) i
    """
    labels = ("first", "second")
    expected = []
    for label in labels:
        with connections[pg.ALIAS].cursor() as cursor:
            cursor.adapters.register_dumper(str, Switch)
            cursor.execute(sql, (label,))
            expected.append(cursor.fetchall())
    assert [rows[0][2] for rows in expected] == [(label, "[1]") for label in labels]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        # Both statements use the same physical cursor before either fetches its rows.
        assert await asyncio.gather(*(async_orm.fetch(pg.ALIAS, sql, (label,)) for label in labels)) == expected
        for label, rows in zip(labels, expected, strict=True):
            assert await async_orm.fetch(pg.ALIAS, sql, (label,)) == rows
        return {"ok": True}

    connection_created.connect(install)
    try:
        check(api)
    finally:
        connection_created.disconnect(install)


def test_loader_constructor_can_register_a_loader_for_a_later_column(on_loop):
    class JSON(psycopg.adapt.Loader):
        def load(self, data):
            return "loaded", bytes(data)

    class FirstColumn(psycopg.adapt.Loader):
        def __init__(self, oid, context):
            super().__init__(oid, context)
            if context.adapters.get_loader(3802, 0) is not JSON:
                context.adapters.register_loader("jsonb", JSON)

        def load(self, data):
            return int(data)

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_loader("int2", FirstColumn)

    sql = """
        SELECT i::smallint, jsonb_build_array(i), i::text, TRUE, i::oid, i::bigint
        FROM generate_series(1, 8) i
    """
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.adapters.register_loader("int2", FirstColumn)
        cursor.execute(sql)
        expected = cursor.fetchall()
    assert expected[0][1] == ("loaded", b"[1]")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await async_orm.fetch(pg.ALIAS, sql, None) == expected
        return {"ok": True}

    connection_created.connect(install)
    try:
        check(api)
    finally:
        connection_created.disconnect(install)


def test_unrelated_loader_descriptors_are_not_called_during_setup(on_loop):
    class Untouched:
        def __get__(self, instance, owner):
            raise AssertionError("unrelated loader was inspected")

    class CustomSmallInt(psycopg.adapt.Loader):
        __init__ = Untouched()

        def load(self, data):
            return int(data)

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            connection.connection.adapters.register_loader("int2", CustomSmallInt)

    api = BoltAPI()

    @api.get("/read")
    async def read():
        sql = "SELECT i, i::text, TRUE, i::oid, i::numeric FROM generate_series(1, 8) i"
        rows = await async_orm.fetch(pg.ALIAS, sql, None)
        assert rows == [(i, str(i), True, i, i) for i in range(1, 9)]
        return {"ok": True}

    connection_created.connect(install)
    try:
        check(api)
    finally:
        connection_created.disconnect(install)
