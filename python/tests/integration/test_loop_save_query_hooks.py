"""Model.save() must respect the private queryset methods used by Django."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import NotSupportedError
from django.db.models import Manager, QuerySet

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_reverse_saves as saves
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = saves.handoffs
statements = saves.statements
family = saves.family
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("related", [False, True])
@pytest.mark.parametrize(("cls", "hook"), [(QuerySet, "_update"), (QuerySet, "_insert"), (Manager, "_insert")])
def test_saved_rows_observe_private_write_hooks(family, handoffs, monkeypatch, related, cls, hook):
    api = BoltAPI()
    owner, first, second, last = family
    rows = type(owner).objects.using(pg.ALIAS)
    other = last.parent
    if hook == "_insert":
        # The object still has a key. Django tries INSERT after a zero-row UPDATE.
        rows.filter(pk=second.pk).delete()
    first.label = "uncommitted"
    original = getattr(cls, hook)
    calls = []

    def inspect_write(self, *args, **kwargs):
        calls.append(get_ident())
        if related and hook == "_update" and len(calls) == 1:
            return original(self, *args, **kwargs)
        raise PermissionError("blocked save")

    @api.get("/read")
    async def read():
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(cls, hook, inspect_write)
            with pytest.raises(PermissionError, match="blocked save"):
                if related:
                    await owner.children.aset([first, second, last], bulk=False)
                else:
                    await second.asave()
        assert len(calls) == (2 if related and hook == "_update" else 1)
        assert all(thread != get_ident() for thread in calls)
        if related:
            assert first.parent is owner and second.parent is owner and last.parent is other
            assert handoffs == ["set"]
        return {"ok": True}

    check(api)
    assert rows.get(pk=first.pk).label == "a"
    assert not owner.children.exists()
    assert rows.filter(pk=second.pk).exists() == (hook == "_update")


def test_reverse_save_does_not_replay_after_zero_row_update(family, handoffs, monkeypatch, statements):
    api = BoltAPI()
    owner, first, missing, _ = family
    rows = type(owner).objects.using(pg.ALIAS)
    rows.filter(pk=missing.pk).delete()
    execute = async_orm._Pool._execute_on

    def unexpected(*args, **kwargs):
        raise AssertionError("Cannot switch to a worker after an UPDATE in this transaction")

    async def install(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith("UPDATE") and result == 0:
            monkeypatch.setattr(QuerySet, "_insert", unexpected)
        return result

    @api.get("/read")
    async def read():
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(async_orm._Pool, "_execute_on", install)
            with pytest.raises(NotSupportedError):
                await owner.children.aadd(first, missing, bulk=False)
        assert not handoffs
        assert [sql.split()[0] for sql in statements] == ["BEGIN", "UPDATE", "UPDATE", "ROLLBACK"]
        return {"ok": True}

    check(api)
    assert not owner.children.exists()
    assert not rows.filter(pk=missing.pk).exists()


@pytest.mark.parametrize(
    ("cls", "hook"), [(Manager, "using"), (Manager, "get_queryset"), (QuerySet, "using"), (QuerySet, "filter")]
)
def test_save_keeps_base_manager_query_hooks_on_worker(family, monkeypatch, cls, hook):
    api = BoltAPI()
    _, item, _, _ = family
    calls = []

    def reject(self, *args, **kwargs):
        calls.append(get_ident())
        raise PermissionError("blocked query")

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(cls, hook, reject)
            with pytest.raises(PermissionError, match="blocked query"):
                await item.asave()
        assert len(calls) == 1 and calls[0] != get_ident()
        return {"ok": True}

    check(api)
