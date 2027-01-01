"""Error ordering, cancellation and connection ownership for pipelined bulk writes."""

from __future__ import annotations

import asyncio

import pytest
from django.db import DataError, IntegrityError, connections

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_batch as batch

on_loop = pg.on_loop
batch_writes = batch.batch_writes
pytestmark = pytest.mark.postgres


@pytest.fixture
def pipelined_writes(batch_writes, monkeypatch):
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "4")
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "2")
    return batch_writes


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_earlier_constraint_failure_precedes_later_parameter_error(pipelined_writes):
    api = BoltAPI()

    @api.get("/ordering")
    async def ordering():
        qs = Tag.objects.using(pg.ALIAS)
        db = connections[pg.ALIAS]
        initial = db.connection, db.autocommit, db.in_atomic_block, db.needs_rollback, db.errors_occurred
        async with async_orm.atomic(pg.ALIAS):
            rows = [Tag(name=name) for name in ("temporary", "rust", "nul\x00byte")]
            # Django stops at the unique violation. Adapting the later NUL
            # must not replace an earlier error already pending on the link.
            with pytest.raises(IntegrityError):
                await qs.abulk_create(rows, batch_size=1)
            assert [(w.params[0], w.slot) for w in pipelined_writes] == [
                ("temporary", 1),
                ("rust", 2),
                ("nul\x00byte", 3),
            ]
            assert isinstance(pipelined_writes[-1].error, DataError)
            assert pipelined_writes[-1].statement.waiter is None
            assert not await qs.filter(name="temporary").aexists()
            assert await qs.filter(name="rust").aupdate(description="after") == 1
        assert (await qs.aget(name="rust")).description == "after"
        assert (db.connection, db.autocommit, db.in_atomic_block, db.needs_rollback, db.errors_occurred) == initial
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/ordering")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("toolbar", [False, True])
def test_cancel_blocked_pipeline_discards_lease_and_all_changes(pipelined_writes, toolbar):
    if toolbar:
        async_orm.enable_debug_toolbar()
    api = BoltAPI()

    @api.get("/cancel")
    async def cancel():
        locked = asyncio.Queue()
        release = asyncio.Event()
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        items = [row async for row in qs[:3]]
        for item in items:
            item.description = "cancelled"

        async def block():
            async with async_orm.transaction(pg.ALIAS) as tx:
                sql = f'SELECT pg_backend_pid() FROM "{Tag._meta.db_table}" WHERE id = %s FOR UPDATE'
                [(pid,)] = await tx.fetch(sql, (items[1].pk,))
                locked.put_nowait(pid)
                await release.wait()

        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            blocker = group.create_task(block())
            holder = await locked.get()
            task = group.create_task(qs.abulk_update(items, ["description"], batch_size=1))
            # Ask PostgreSQL when the second UPDATE reaches the lock.
            sql = (
                "SELECT pid FROM pg_stat_activity "
                "WHERE datname = current_database() AND %s = ANY(pg_blocking_pids(pid))"
            )
            while not (waiting := await async_orm.fetch(pg.ALIAS, sql, (holder,))):
                await asyncio.sleep(0)
            first = pipelined_writes[0].statement
            second = pipelined_writes[1].statement
            _, _, rowcount = await first.waiter
            assert rowcount == 1
            assert waiting == [(second.link.connection.info.backend_pid,)] and second.pending
            expected = items[:2] if toolbar else items
            assert [w.params[-1] for w in pipelined_writes] == [item.pk for item in expected]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert second.link.closed
            # Only the cancelled lease can make room for this transaction.
            async with async_orm.atomic(pg.ALIAS):
                assert [row.description async for row in qs[:3]] == ["", "", ""]
            release.set()
            await blocker
            assert [row.description async for row in qs[:3]] == ["", "", ""]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cancel")
        assert response.status_code == 200, response.text
