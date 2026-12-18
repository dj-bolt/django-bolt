"""Exercise PostgreSQL row locks in nested queries on both transaction paths."""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager

import pytest
from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import Subquery, TextField, Value
from django.db.models.functions import Coalesce
from django.db.models.sql.compiler import SQLCompiler, SQLDeleteCompiler, SQLInsertCompiler, SQLUpdateCompiler
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@contextmanager
def compiled_natively():
    calls = []
    codes = {cls.as_sql.__code__ for cls in (SQLCompiler, SQLDeleteCompiler, SQLInsertCompiler, SQLUpdateCompiler)}
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code in codes:
            calls.append(frame.f_code.co_qualname)

    try:
        sys.setprofile(observe)
        yield
    finally:
        sys.setprofile(previous)
    assert not calls


def targets(tags):
    locked = tags.filter(name="rust").select_for_update(skip_locked=True)
    return tags.filter(pk__in=locked.values("pk"))


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_transaction_owns_a_subquery_lock_until_commit(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        row_locked = asyncio.Event()
        inspected = asyncio.Event()

        async def lock():
            async with async_orm.transaction(pg.ALIAS) as first:
                assert (await first.get(targets(tags))).name == "rust"
                row_locked.set()
                await inspected.wait()
                assert await first.update(targets(tags), description="owned") == 1

        async def inspect():
            await row_locked.wait()
            async with async_orm.transaction(pg.ALIAS) as second:
                assert await second.all(targets(tags)) == []
                assert (await second.get(tags, name="rust")).description == ""
            inspected.set()

        with compiled_natively():
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                group.create_task(lock())
                group.create_task(inspect())
            async with async_orm.atomic(pg.ALIAS):
                assert (await targets(tags).aget()).description == "owned"
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_worker_checks_nested_lock_against_the_real_transaction(on_loop):
    api = BoltAPI()

    @sync_to_async
    def exercise():
        tags = Tag.objects.using(pg.ALIAS)
        with compiled_natively(), pytest.raises(TransactionManagementError, match="outside of a transaction"):
            list(targets(tags))
        with transaction.atomic(using=pg.ALIAS), compiled_natively():
            assert [tag.name for tag in targets(tags)] == ["rust"]
            assert targets(tags).update(description="worker") == 1

    @api.get("/read")
    async def read():
        async with asyncio.timeout(10):
            await exercise()
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_bulk_assignments_and_delete_keep_nested_locks_on_atomic_lease(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        tags = Tag.objects.using(pg.ALIAS)
        with compiled_natively():
            async with async_orm.atomic(pg.ALIAS):
                assert await tags.select_for_update().filter(name="rust").aupdate(description="locked") == 1
                inner = tags.filter(name="rust").select_for_update().values("description")[:1]
                target = targets(tags)
                assert await target.acount() == 1
                assert await target.aexists()
                other, direct, coalesced = await tags.abulk_create(
                    [
                        Tag(name="new", description=Subquery(inner)),
                        Tag(name="direct", description=inner),
                        Tag(name="coalesced", description=Coalesce(inner, Value("missing", output_field=TextField()))),
                    ]
                )
                for item in (other, direct, coalesced):
                    assert (await tags.aget(pk=item.pk)).description == "locked"
                assert await target.aupdate(description="updated") == 1
                other.description = Subquery(inner)
                assert await tags.abulk_update([other], fields=["description"]) == 1
                assert (await tags.aget(pk=other.pk)).description == "updated"
                _, deleted = await target.adelete()
                assert deleted[Tag._meta.label] == 1
                assert not await tags.filter(name="rust").aexists()
        return {"ok": True}

    check(api)
