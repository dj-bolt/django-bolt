"""Ensure multi-batch writes are pipelined in order and only within a lease."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from django.db import DataError, IntegrityError
from django.db.backends.utils import CursorWrapper
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@dataclass
class Write:
    action: str
    params: tuple
    slot: int
    statement: async_orm._Statement
    error: DataError | None = None


@pytest.fixture
def batch_writes(on_loop, monkeypatch):
    # Other API tests can register the toolbar for the whole process.
    monkeypatch.setattr(async_orm, "_djdt_enabled", False)
    writes = []
    execute = CursorWrapper.execute

    def trace(cursor, sql, params=None):
        statement = cursor.cursor
        if not isinstance(statement, async_orm._Statement) or not sql.startswith(("INSERT ", "UPDATE ")):
            return execute(cursor, sql, params)
        # The transaction itself holds one reservation until commit or rollback.
        write = Write(sql.split()[0], tuple(params), statement.link.in_flight - 1, statement)
        writes.append(write)
        try:
            return execute(cursor, sql, params)
        except DataError as error:
            write.error = error
            raise

    monkeypatch.setattr(CursorWrapper, "execute", trace)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield writes
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("depth", [1, 3])
def test_ordered_bounded_groups_and_rollback(batch_writes, monkeypatch, depth):
    monkeypatch.setenv(async_orm.PIPELINE_VARIABLE, str(depth))
    api = BoltAPI()

    @api.get("/batch")
    async def route():
        tags = Tag.objects.using(pg.ALIAS)
        async with async_orm.atomic(pg.ALIAS):
            names = [f"test-{i}" for i in range(7)]
            objects = await tags.abulk_create([Tag(name=name) for name in names], batch_size=1)
            assert [(w.action, w.params[0], w.slot) for w in batch_writes] == [
                ("INSERT", name, i % depth + 1) for i, name in enumerate(names)
            ]
            batch_writes.clear()
            for obj in objects:
                obj.description = obj.name
            # Send keys out of order so sorting the updates would fail this check.
            updates = objects[::2] + objects[1::2]
            expected = [("UPDATE", obj.pk, i % depth + 1) for i, obj in enumerate(updates)]
            assert await tags.abulk_update(updates, ["description"], batch_size=1) == 7
            assert [(w.action, w.params[-1], w.slot) for w in batch_writes] == expected
            assert [(await tags.aget(pk=obj.pk)).description for obj in objects] == names
            with pytest.raises(IntegrityError):
                await tags.abulk_create([Tag(name=x) for x in ("temp", "rust", "later", "unused")], batch_size=1)
            assert not await tags.filter(name__in=["temp", "later", "unused"]).aexists()
            assert await tags.filter(name__startswith="test-").acount() == 7
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/batch")
        assert response.status_code == 200, response.text
