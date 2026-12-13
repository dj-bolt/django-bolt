"""Connection scheduling when many tasks try to start a statement together."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop


@pytest.mark.postgres
def test_opening_a_connection_gives_free_pipeline_slots_to_existing_waiters(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "3")
    api = BoltAPI()

    @api.get("/pipeline")
    async def pipeline():
        pool = async_orm._pool_of(asyncio.get_running_loop(), pg.ALIAS)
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


def test_waiters_are_fifo_while_a_pipeline_is_stalled(monkeypatch):
    """A cancelled reservation must not send more work behind a slow query."""
    monkeypatch.setattr(async_orm, "_connection_limit", 1)
    pool = async_orm._Pool("test", None, {}, object, {})
    pool.pipeline_depth = 3
    pool.opened = 1
    stalled = True
    probes = 0

    def is_stalled(after):
        nonlocal probes
        probes += 1
        return stalled

    async def check():
        nonlocal stalled
        link = SimpleNamespace(
            born=asyncio.get_running_loop().time(),
            cancelling=False,
            closed=False,
            in_flight=2,
            native=SimpleNamespace(stalled=is_stalled),
        )
        pool.links.append(link)
        tasks = [asyncio.create_task(pool.acquire()) for _ in range(4)]
        await asyncio.sleep(0)
        # Additional arrivals queue instead of rescanning all stalled links.
        assert probes == 1
        tasks[1].cancel()
        link.in_flight -= 1
        pool.settle(link)
        assert link.in_flight == 1
        stalled = False
        link.in_flight = 0
        link.suspect = False
        pool.settle(link)
        assert [await tasks[i] for i in (0, 2, 3)] == [link] * 3
        assert link.in_flight == 3
        assert not pool.waiters
        pool.expirer.cancel()

    asyncio.run(check())


def test_exclusive_pool_never_pipelines_even_if_worker_allows_it(monkeypatch):
    monkeypatch.setattr(async_orm, "_connection_limit", 1)
    monkeypatch.setattr(async_orm, "_pipeline_depth", 8)
    pool = async_orm._Pool("exclusive", None, {}, object, {})
    pool.opened = 1
    pool.pipeline_depth = 1

    async def check():
        link = SimpleNamespace(in_flight=1)
        pool.links.append(link)
        tasks = [asyncio.create_task(pool.acquire()) for _ in range(2)]
        await asyncio.sleep(0)
        assert len(pool.waiters) == 2
        for pending, task in zip((1, 0), tasks, strict=True):
            link.in_flight = 0
            pool._serve_waiters(link)
            assert link.in_flight == 1
            assert len(pool.waiters) == pending
            assert await task is link
        pool.expirer.cancel()

    asyncio.run(check())
