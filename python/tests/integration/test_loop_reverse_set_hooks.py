"""Preserve custom row evaluation when replacing a nullable reverse relation."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import NotSupportedError
from django.db.models import QuerySet
from django.db.models.query import FlatValuesListIterable, ModelIterable

from django_bolt import BoltAPI, async_orm

from . import test_loop_reverse_writes as reverse
from .test_loop_native import check

on_loop = reverse.on_loop
handoffs = reverse.handoffs
statements = reverse.statements
family = reverse.family
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize(
    ("cls", "method"),
    [(QuerySet, "__iter__"), (QuerySet, "_fetch_all"), (ModelIterable, "__iter__"), (ModelIterable, "__init__")],
)
def test_reverse_set_only_detaches_visible_children(family, monkeypatch, cls, method):
    api = BoltAPI()
    owner, first, hidden, added = family
    children = owner.children
    original = getattr(cls, method)
    calls = []

    def visible(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        qs = self.queryset if cls is ModelIterable else self
        if qs.model is type(owner) and qs._iterable_class is ModelIterable:
            calls.append(get_ident())
            if method == "__iter__":
                return (obj for obj in result if obj != hidden)
            if method == "_fetch_all":
                qs._result_cache = [obj for obj in qs._result_cache if obj != hidden]
            else:
                self.queryset = qs.exclude(pk=hidden.pk)
        return result

    # Compare with unmodified Django's synchronous set() on the same rows.
    with monkeypatch.context() as patch:
        patch.setattr(cls, method, visible)
        children.set([added])
    assert set(children.all()) == {hidden, added}
    children.set([first, hidden])
    calls.clear()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(cls, method, visible)
            await children.aset([added])
        assert {obj async for obj in children.all()} == {hidden, added}
        assert calls and get_ident() not in calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    ("cls", "method"),
    [(QuerySet, "__aiter__"), (FlatValuesListIterable, "__iter__"), (FlatValuesListIterable, "__init__")],
)
def test_reverse_set_does_not_invoke_projection_hooks(family, monkeypatch, cls, method):
    api = BoltAPI()
    owner, _, _, added = family

    def unexpected(*args, **kwargs):
        raise AssertionError("Django's reverse set() iterates model instances synchronously")

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(cls, method, unexpected)
            await owner.children.aset([added])
        assert {obj async for obj in owner.children.all()} == {added}
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("clear", [False, True])
def test_reverse_set_rechecks_empty_add_after_removing_members(family, monkeypatch, clear):
    api = BoltAPI()
    owner, first, second, _ = family
    children = owner.children
    execute = async_orm._Pool._execute_on

    def added(*objects, **kwargs):
        raise AssertionError("cannot call an application hook on a transaction lease")

    async def attach(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith("UPDATE") and children.model._meta.db_table in sql:
            monkeypatch.setattr(children, "add", added)
        return result

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(async_orm._Pool, "_execute_on", attach)
            with pytest.raises(NotSupportedError):
                await children.aset([], clear=clear)
        assert {obj async for obj in children.all()} == {first, second}
        return {"ok": True}

    check(api)
