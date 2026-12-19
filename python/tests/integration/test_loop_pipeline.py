"""Connection scheduling when many tasks try to start a statement together."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


def test_opening_a_connection_gives_free_pipeline_slots_to_existing_waiters(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "3")
    api = BoltAPI()

    @api.get("/pipeline")
    async def pipeline():
        pool = async_orm._database_on(asyncio.get_running_loop(), pg.ALIAS).pool
        # All four readers start before the first socket finishes opening.
        # Hold their reservations so no query completion can wake a waiter.
        reservations = [asyncio.create_task(pool.acquire()) for _ in range(4)]
        link = await reservations[0]
        try:
            await asyncio.sleep(0)
            assert reservations[1].done() and reservations[2].done()
            assert reservations[1].result() is reservations[2].result() is link
            assert not reservations[3].done()
            assert link.in_flight == 3
            pool.finished(link)
            assert await reservations[3] is link
            assert link.in_flight == 3
        finally:
            for task in reservations:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            while link.in_flight:
                pool.finished(link)
        assert await async_orm.fetch(pg.ALIAS, "SELECT 1", ()) == [(1,)]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/pipeline").json() == {"ok": True}


def test_waiters_are_fifo_while_a_pipeline_is_stalled(on_loop, monkeypatch):
    """A cancelled reservation must not send more work behind a slow query."""
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "1")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "2")
    api = BoltAPI()

    @api.get("/fifo")
    async def fifo():
        pool = async_orm._database_on(asyncio.get_running_loop(), pg.ALIAS).pool
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            async with async_orm.transaction(pg.ALIAS) as tx:
                sql = "SELECT pg_advisory_xact_lock(1)"
                await tx.fetch(sql)
                link = await pool.acquire()
                blocked = group.create_task(async_orm.fetch(pg.ALIAS, sql, ()))
                pid = link.connection.info.backend_pid
                while await tx.fetch("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,)) != [(True,)]:
                    await asyncio.sleep(0)

                first = group.create_task(pool.acquire())
                await asyncio.sleep(0)
                assert len(pool.waiters) == 1
                # Give back an unused reservation while PostgreSQL still waits.
                threshold = pool.slow_after
                pool.slow_after = 0
                while not link.native.stalled(pool.slow_after):
                    await asyncio.sleep(0)
                pool.finished(link)
                assert link.in_flight == 1 and not first.done()

                # The socket is eligible again. New arrivals must queue behind
                # the first waiter even though there is now an unused slot.
                pool.slow_after = threshold
                cancelled, third, fourth = [group.create_task(pool.acquire()) for _ in range(3)]
                await asyncio.sleep(0)
                assert len(pool.waiters) == 4
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled

                pool.settle(link)
                waiting = {first, third, fourth}
                for expected in (first, third, fourth):
                    done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    assert done == {expected}
                    assert expected.result() is link and link.in_flight == 2
                    pool.finished(link)
                assert not pool.waiters
            await blocked
            assert not link.in_flight
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/fifo")
        assert response.status_code == 200, response.text


def test_exclusive_pool_never_pipelines_even_if_worker_allows_it(on_loop, monkeypatch):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "1")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    api = BoltAPI()

    @api.get("/exclusive")
    async def exclusive():
        entered = asyncio.Queue()
        release = [asyncio.Event() for _ in range(3)]

        async def hold(i):
            async with async_orm.transaction(pg.ALIAS) as tx:
                [(pid,)] = await tx.fetch("SELECT pg_backend_pid()")
                entered.put_nowait((i, pid))
                await release[i].wait()

        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            for i in range(3):
                group.create_task(hold(i))
            first, pid = await entered.get()
            assert first == 0
            pool = asyncio.get_running_loop()._query_pools["transaction", pg.ALIAS]
            for i in range(3):
                if i:
                    assert await entered.get() == (i, pid)
                assert len(pool.waiters) == 2 - i
                assert pool.links[0].in_flight == 1
                release[i].set()
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/exclusive")
        assert response.status_code == 200, response.text
