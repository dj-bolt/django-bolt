"""Observe request-local Django wrapper access on a warmed PostgreSQL loop."""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from inspect import CO_COROUTINE

import django
import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.utils.connection import BaseConnectionHandler

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_columns as columns
from . import test_loop_native_writes as writes

on_loop = pg.on_loop
entries = columns.entries
record = writes.record
pytestmark = pytest.mark.postgres


@contextmanager
def loop_coroutines():
    """Count entries once, even if a coroutine resumes on a different OS thread."""
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID
    loop = asyncio.get_running_loop()
    starts = []

    def started(code, _offset):
        if (
            code.co_filename == async_orm.__file__
            and code.co_flags & CO_COROUTINE
            and asyncio._get_running_loop() is loop
        ):
            starts.append(code.co_qualname)

    monitor.use_tool_id(tool, "loop ORM coroutines")
    try:
        monitor.register_callback(tool, monitor.events.PY_START, started)
        monitor.set_events(tool, monitor.events.PY_START)
        yield starts
    finally:
        monitor.set_events(tool, 0)
        monitor.register_callback(tool, monitor.events.PY_START, None)
        monitor.free_tool_id(tool)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_warm_read_only_awaits_the_driver_for_database_work(on_loop):
    api = BoltAPI()

    @api.get("/reads")
    async def reads():
        authors = Author.objects.using(pg.ALIAS)
        ada = await authors.aget(name="Ada")

        # New requests get their own Django wrapper, even when the pool is warm.
        async def lookup():
            wrapper = connections[pg.ALIAS]
            wrapper.__dict__.pop("pg_version", None)
            with loop_coroutines() as starts:
                row = await authors.aget(pk=ada.pk)
            assert row == ada and row is not ada
            assert wrapper.__dict__["pg_version"] > 0
            return starts

        return {"coroutines": await asyncio.create_task(lookup())}

    with TestClient(api) as client:
        response = client.get("/reads")
        assert response.status_code == 200, response.text
        starts = response.json()["coroutines"]
        assert starts.count("_aget") == 1
        assert starts.count("_Pool.fetch") == 1
        assert not {"_prepare", "_Pool.acquire", "_build_native"}.intersection(starts), starts


@contextmanager
def one_wrapper(expected=1):
    lookups = []
    code = BaseConnectionHandler.__getitem__.__code__

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is code and frame.f_locals["self"] is connections:
            lookups.append(frame.f_locals["alias"])

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        yield
    finally:
        sys.setprofile(previous)
    assert lookups == [pg.ALIAS] * expected


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_each_native_read_uses_its_own_request_wrapper_once(on_loop):
    api = BoltAPI()

    @api.get("/reads")
    async def reads():
        rows = Author.objects.using(pg.ALIAS)
        ada = await rows.aget(name="Ada")
        with one_wrapper():
            assert await rows.aget(pk=ada.pk) == ada
        with one_wrapper():
            assert await rows.afirst() == ada
        with one_wrapper():
            assert await rows.acount() == 3
        with one_wrapper():
            assert await rows.aexists()
        with one_wrapper():
            assert await rows.aaggregate(n=models.Count("*")) == {"n": 3}
        with one_wrapper():
            assert (await rows.ain_bulk([ada.pk]))[ada.pk] == ada
        with one_wrapper():
            assert [a async for a in rows.filter(pk=ada.pk)] == [ada]
        with one_wrapper():
            assert [a async for a in rows.filter(pk=ada.pk).aiterator()] == [ada]
        with one_wrapper():
            assert await sync_to_async(rows.get)(pk=ada.pk) == ada
        with one_wrapper():
            assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        async with async_orm.transaction(pg.ALIAS) as tx:
            with one_wrapper():
                assert await tx.get(rows, pk=ada.pk) == ada
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/reads")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_json_conversions_share_the_request_wrapper_across_chunks(entries):
    api = BoltAPI()
    expected = list(entries.values_list("part", flat=True))

    @api.get("/read")
    async def read():
        items = entries.model.objects.using(pg.ALIAS).order_by("pk")
        assert await items.acount() == len(expected)
        with one_wrapper():
            assert (await items.afirst()).part == expected[0]
        with one_wrapper():
            parts = items.values_list("part", flat=True)
            assert [part async for part in parts.aiterator(chunk_size=2)] == expected
        return {"ok": True}

    columns.check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_each_native_write_uses_its_own_request_wrapper_once(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        first = await rows.acreate(label="a")
        with one_wrapper():
            second = await rows.acreate(label="b")
        first.count = 1
        with one_wrapper():
            await first.asave(update_fields=["count"])
        with one_wrapper():
            assert await rows.filter(pk=first.pk).aupdate(count=models.F("count") + 1) == 1
        with one_wrapper():
            assert await rows.abulk_update([first, second], ["count"]) == 2
        with one_wrapper():
            assert (await rows.filter(pk=first.pk).adelete())[0] == 1
        with one_wrapper():
            assert (await second.adelete())[0] == 1
        # Django 5.2 also checks backend features in _prepare_for_bulk_create().
        async with async_orm.atomic(pg.ALIAS) as tx:
            with one_wrapper(expected=2 if django.VERSION < (6, 0) else 1):
                inserted = await rows.abulk_create([record(label="c"), record(label="d")])
                assert all(item.pk for item in inserted)
            with one_wrapper():
                assert await tx.update(rows.filter(label="c"), count=3) == 1
        assert [item.count async for item in rows.order_by("label")] == [3, 0]
        return {"ok": True}

    writes.run(api)
