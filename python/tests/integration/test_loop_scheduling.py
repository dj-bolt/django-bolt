"""Verify short read scheduling with real PostgreSQL sessions."""

from __future__ import annotations

import asyncio
import contextlib
import threading

import pytest
from django.db import DataError, OperationalError
from django.db.backends.signals import connection_created
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
on_loop_through_a_slow_link = pg.on_loop_through_a_slow_link
pytestmark = pytest.mark.postgres


async def _quick(value):
    rows = await async_orm.fetch(pg.ALIAS, "SELECT pg_backend_pid(), %s::int", (value,))
    [(pid, seen)] = rows
    assert seen == value
    return pid


async def _lock(key):
    [(pid, _)] = await async_orm.fetch(pg.ALIAS, "SELECT pg_backend_pid(), pg_advisory_xact_lock(%s)", (key,))
    return pid


def _exercise(handler):
    api = BoltAPI()
    api.get("/sessions")(handler)
    with TestClient(api) as client:
        response = client.get("/sessions")
        assert response.status_code == 200, response.text
        return response.json()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize(("depth", "sessions"), [(1, 4), (2, 2), (16, 1)])
def test_warm_reads_use_a_pipeline_before_idle_connections(on_loop, monkeypatch, depth, sessions):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "4")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, str(depth))
    # A slow CI machine must not change which statements count as fast.
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        # Open spare sockets for unknown work. The same sockets can
        # later serve the known short query in fewer pipelines.
        cold = await asyncio.gather(*(async_orm.fetch(pg.ALIAS, f"SELECT pg_backend_pid(), {n}", ()) for n in range(4)))
        for n in range(6):
            await _quick(n)
        before = async_orm.pool_stats(pg.ALIAS)["pipelined"]
        hot = await asyncio.gather(*(_quick(n) for n in range(4)))
        assert async_orm.pool_stats(pg.ALIAS)["pipelined"] - before == 4 - sessions
        return {"cold": len({rows[0][0] for rows in cold}), "hot": len(set(hot))}

    with override_settings(BOLT_ORM_POOL_STATS=True):
        assert _exercise(reads) == {"cold": 4, "hot": sessions}


@pytest.mark.parametrize(("depth", "sessions"), [(2, 4), (4, 2), (8, 1)])
def test_warm_reads_share_one_connection_before_opening_another(on_loop, monkeypatch, depth, sessions):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "8")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, str(depth))
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        for n in range(6):
            await _quick(n)
        pids = await asyncio.gather(*(_quick(n) for n in range(8)))
        return {"sessions": len(set(pids))}

    assert _exercise(reads) == {"sessions": sessions}


@pytest.mark.parametrize(("limit", "cancel_opener"), [(2, False), (2, True), (8, False)])
def test_unknown_or_blocked_work_keeps_independent_capacity(on_loop, monkeypatch, limit, cancel_opener):
    """A blocked query must not hold the short query's next batch."""
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, str(limit))
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        for n in range(6):
            await _quick(n)
        async with asyncio.timeout(15):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.fetch("SELECT pg_advisory_xact_lock(42)")
                blocked = asyncio.create_task(async_orm.fetch(pg.ALIAS, "SELECT pg_advisory_xact_lock(42)", ()))
                try:
                    while True:
                        blockers = await tx.fetch(
                            "SELECT pid FROM pg_stat_activity WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                        )
                        if blockers:
                            break
                        await asyncio.sleep(0)
                    burst = [asyncio.create_task(_quick(n)) for n in range(6)]
                    if cancel_opener:
                        # Cancel the task opening the spare socket. The
                        # queued readers must still get a connection.
                        await asyncio.sleep(0)
                        opener = burst.pop(0)
                        opener.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await opener
                    fast = await asyncio.gather(*burst)
                    assert blockers[0][0] not in fast
                finally:
                    blocked.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await blocked
            after = await asyncio.gather(*(_quick(n) for n in range(6)))
            return {"during": len(set(fast)), "after": len(set(after))}

    assert _exercise(reads) == {"during": 1, "after": 1}


@pytest.mark.parametrize("margin", [0.001, 0.03])
def test_a_query_that_slows_down_returns_to_separate_sessions(on_loop, monkeypatch, margin):
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "4")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")

    async def reads():
        async def run(delay):
            [(pid,)] = await async_orm.fetch(pg.ALIAS, "SELECT pg_backend_pid() FROM pg_sleep(%s)", (delay,))
            return pid

        for _ in range(8):
            await run(0.0)
        hot = await asyncio.gather(run(0.0), run(0.0))
        assert hot[0] == hot[1]
        monkeypatch.setattr(async_orm, "_SLOW_MARGIN", margin)
        await run(0.05)
        slow = await asyncio.gather(*(run(0.05) for _ in range(4)))
        return {"sessions": len(set(slow))}

    assert _exercise(reads) == {"sessions": 4}


def test_slow_follower_stops_short_read_scheduling(on_loop, monkeypatch):
    """A parameter can make the second call in an established pipeline slow."""
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "4")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        for n in range(6):
            await _lock(n)
        async with asyncio.timeout(15):
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.fetch("SELECT pg_advisory_xact_lock(42)")
                first = asyncio.create_task(_lock(1))
                second = asyncio.create_task(_lock(42))
                first_pid = await first
                # The second query must wait for COMMIT. Count any
                # gap after the first reply so CPU load cannot affect
                # the warmup or the result of the test.
                monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 0.0)
            assert first_pid == await second
        monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)
        cold = await asyncio.gather(*(_lock(n) for n in range(4)))
        return {"sessions": len(set(cold))}

    assert _exercise(reads) == {"sessions": 4}


def test_batch_flush_preserves_statement_boundaries_on_error(on_loop, monkeypatch):
    """A failed statement has its own sync point even when sent in one batch."""
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "4")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        async def run(divisor):
            [(pid, txn, result)] = await async_orm.fetch(
                pg.ALIAS, "SELECT pg_backend_pid(), txid_current(), 12 / %s::int", (divisor,)
            )
            return pid, txn, result

        for n in range(1, 7):
            await run(n)
        first, error, last = await asyncio.gather(run(2), run(0), run(3), return_exceptions=True)
        assert isinstance(error, DataError)
        assert first[0] == last[0]
        assert first[1] != last[1]
        return {"before": first[2], "after": last[2]}

    assert _exercise(reads) == {"before": 6, "after": 4}


def test_a_cancelled_read_loses_the_short_read_hint(on_loop, monkeypatch):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "8")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        for n in range(6):
            await _lock(n)
        hot = await asyncio.gather(*(_lock(n) for n in range(4)))
        assert len(set(hot)) == 1
        async with asyncio.timeout(15), async_orm.transaction(pg.ALIAS) as tx:
            await tx.fetch("SELECT pg_advisory_xact_lock(42)")
            blocked = asyncio.create_task(_lock(42))
            probe = "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))"
            while await tx.fetch(probe, (hot[0],)) != [(True,)]:
                await asyncio.sleep(0)
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
            while await tx.fetch(probe, (hot[0],)) != [(False,)]:
                await asyncio.sleep(0)
        cold = await asyncio.gather(*(_lock(n) for n in range(4)))
        return {"before": len(set(hot)), "after": len(set(cold))}

    assert _exercise(reads) == {"before": 1, "after": 4}


def test_short_query_history_has_a_limit(on_loop, monkeypatch):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "4")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        for n in range(6):
            await _quick(n)
        hot = await asyncio.gather(*(_quick(n) for n in range(4)))
        for n in range(150):
            assert await async_orm.fetch(pg.ALIAS, f"SELECT {n}", ()) == [(n,)]
        cold = await asyncio.gather(*(_quick(n) for n in range(4)))
        return {"before": len(set(hot)), "after": len(set(cold))}

    assert _exercise(reads) == {"before": 1, "after": 4}


@pytest.mark.parametrize("on_loop_through_a_slow_link", [0.25], indirect=True)
def test_timeout_waiting_for_a_shared_connection_to_open(on_loop_through_a_slow_link, monkeypatch):
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "8")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.02)

    async def reads():
        for n in range(6):
            await _quick(n)
        # Retire the idle socket. The next two reads share the opening
        # socket even though the pool is below its connection limit.
        monkeypatch.setattr(async_orm, "_lifetime_seconds", 0.0)
        opening = asyncio.create_task(_quick(1))
        try:
            await asyncio.sleep(0)
            with pytest.raises(OperationalError) as error:
                await _quick(2)
        finally:
            await opening
        return {"reason": str(error.value)}

    assert _exercise(reads) == {
        "reason": f"No loop connection to the database {pg.ALIAS!r} came free in 0.02 seconds. "
        "A loop connection was still opening."
    }


def test_a_later_opening_cannot_put_short_waiters_behind_a_lock(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_ORM_THREADS", "2")
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "3")
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "8")
    monkeypatch.setattr(async_orm, "_SLOW_MARGIN", 1.0)

    async def reads():
        loop = asyncio.get_running_loop()
        release = threading.Event()
        opened = asyncio.Queue()

        def hold_first(connection, **kwargs):
            if connection.alias == pg.ALIAS:
                pid = connection.connection.info.backend_pid
                loop.call_soon_threadsafe(opened.put_nowait, pid)
                assert release.wait(15)

        def announce(connection, **kwargs):
            if connection.alias == pg.ALIAS:
                loop.call_soon_threadsafe(opened.put_nowait, connection.connection.info.backend_pid)

        for n in range(6):
            initial = await _quick(n)
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks, async_orm.transaction(pg.ALIAS) as tx:
            await tx.fetch("SELECT pg_advisory_xact_lock(42), pg_advisory_xact_lock(43)")
            # Wait for PostgreSQL to confirm that the first socket is busy.
            probe = "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))"
            tasks.create_task(_lock(42))
            while await tx.fetch(probe, (initial,)) != [(True,)]:
                await asyncio.sleep(0)
            connection_created.connect(hold_first)
            try:
                hot = [tasks.create_task(_quick(1))]
                first = await opened.get()
                connection_created.disconnect(hold_first)
                connection_created.connect(announce)
                hot.extend(tasks.create_task(_quick(n)) for n in range(2, 6))
                tasks.create_task(_lock(43))
                later = await opened.get()
                while await tx.fetch(probe, (later,)) != [(True,)]:
                    await asyncio.sleep(0)
            finally:
                release.set()
                connection_created.disconnect(hold_first)
                connection_created.disconnect(announce)
            await hot[0]
        assert all(task.result() == first for task in hot)
        return {"sessions": len({task.result() for task in hot})}

    assert _exercise(reads) == {"sessions": 1}
