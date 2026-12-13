"""Ensure multi-batch writes are pipelined in order and only within a lease."""

import pytest
from django.db import IntegrityError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("depth", [1, 3])
def test_ordered_bounded_groups_and_rollback(on_loop, monkeypatch, depth):
    # Other API tests can register the toolbar for the whole process.
    # Exercise the uninstrumented path at the configured pipeline depth.
    monkeypatch.setattr(async_orm, "_djdt_enabled", False)
    monkeypatch.setattr(async_orm, "_sentry_is_on", lambda: False)
    api = BoltAPI()
    sent = []
    execute = async_orm._Statement.execute
    wait = async_orm._Statement.wait

    def trace(statement, sql, params=None):
        if sql.startswith(("INSERT ", "UPDATE ")):
            sent.append(sql.split()[0])
        return execute(statement, sql, params)

    async def observe(statement):
        if sent and sent[-1] != "wait":
            sent.append("wait")
        await wait(statement)

    monkeypatch.setattr(async_orm._Statement, "execute", trace)
    monkeypatch.setattr(async_orm._Statement, "wait", observe)
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, str(depth))

    @api.get("/batch")
    async def route():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            for action in ("INSERT", "UPDATE"):
                sent.clear()
                if action == "INSERT":
                    objects = await tags.abulk_create([Tag(name=f"test-{i}") for i in range(7)], batch_size=1)
                else:
                    for obj in objects:
                        obj.description = obj.name
                    assert await tags.abulk_update(objects, ["description"], batch_size=1) == 7
                assert sent == ([action] * depth + ["wait"]) * (6 // depth) + [action, "wait"]
            assert [(await tags.aget(pk=obj.pk)).description for obj in objects] == [f"test-{i}" for i in range(7)]
            with pytest.raises(IntegrityError):
                await tags.abulk_create([Tag(name=x) for x in ("temp", "rust", "later", "unused")], batch_size=1)
            assert not await tags.filter(name__in=["temp", "later", "unused"]).aexists()
            assert await tags.filter(name__startswith="test-").acount() == 7
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
        response = client.get("/batch")
        assert response.status_code == 200, response.text
    async_orm.configure()
