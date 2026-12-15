"""Check loop decoding against Django's PostgreSQL cursor."""

from __future__ import annotations

import sys
from contextlib import contextmanager

import psycopg
import pytest
from django.db import connections
from django.db.backends.signals import connection_created

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@contextmanager
def native_batches():
    """Record whether each delivered batch still needs psycopg's loaders."""
    batches = []
    fetchall = async_orm._Statement.fetchall.__code__

    def trace(frame, event, arg):
        if event == "call" and frame.f_code is fetchall:
            batches.append(frame.f_locals["self"].result[0] is None)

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
