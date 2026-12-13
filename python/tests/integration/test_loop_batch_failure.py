"""Error ordering, cancellation and connection ownership for pipelined bulk writes."""

import asyncio

import pytest
from django.db import IntegrityError, connections
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def pipelined_writes(on_loop, monkeypatch):
    # Debug Toolbar registration is process-wide and can outlive an API.
    monkeypatch.setattr(async_orm, "_djdt_enabled", False)
    monkeypatch.setattr(async_orm, "_sentry_is_on", lambda: False)
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, "4")
    monkeypatch.setenv(async_orm.CONNECTIONS_VARIABLE, "2")
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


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
def test_cancel_blocked_pipeline_discards_lease_and_all_changes(pipelined_writes, monkeypatch, toolbar):
    if toolbar:
        async_orm.enable_debug_toolbar()
    api = BoltAPI()

    @api.get("/cancel")
    async def cancel():
        locked = asyncio.Event()
        release = asyncio.Event()
        first_done = asyncio.Event()
        sent = []
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        items = [row async for row in qs[:3]]
        for item in items:
            item.description = "cancelled"

        async def block():
            async with async_orm.transaction(pg.ALIAS) as tx:
                await tx.fetch(f'SELECT id FROM "{Tag._meta.db_table}" WHERE id = %s FOR UPDATE', (items[1].pk,))
                locked.set()
                await release.wait()

        execute = async_orm._Statement.execute
        wait = async_orm._Statement.wait

        def trace(statement, sql, params=None):
            if sql.startswith("UPDATE "):
                sent.append(statement)
            return execute(statement, sql, params)

        async def observe(statement):
            await wait(statement)
            if sent and sent[0] is statement:
                first_done.set()

        monkeypatch.setattr(async_orm._Statement, "execute", trace)
        monkeypatch.setattr(async_orm._Statement, "wait", observe)
        async with asyncio.timeout(5):
            blocker = asyncio.create_task(block())
            try:
                await locked.wait()
                task = asyncio.create_task(qs.abulk_update(items, ["description"], batch_size=1))
                await first_done.wait()
                # The first change happened, the second waits on the lock,
                # and only an uninstrumented pipeline queues the third.
                assert len(sent) == (2 if toolbar else 3) and sent[1].pending
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert sent[0].link.closed
                # With a two-lease limit, another transaction can start only
                # once the cancelled lease has released its place.
                async with async_orm.atomic(pg.ALIAS):
                    assert [row.description async for row in qs[:3]] == ["", "", ""]
            finally:
                release.set()
                await blocker
            assert [row.description async for row in qs[:3]] == ["", "", ""]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/cancel")
        assert response.status_code == 200, response.text
