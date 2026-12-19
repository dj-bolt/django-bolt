"""Keep Django's synchronous values_list() semantics when changing many-to-many links."""

from __future__ import annotations

from threading import get_ident

import pytest
from django import VERSION
from django.db import NotSupportedError
from django.db.models import QuerySet
from django.db.models.query import FlatValuesListIterable

from django_bolt import BoltAPI, async_orm
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize(
    ("cls", "method"),
    [
        (QuerySet, "__iter__"),
        (QuerySet, "_fetch_all"),
        (FlatValuesListIterable, "__iter__"),
        (FlatValuesListIterable, "__init__"),
    ],
)
def test_many_set_only_removes_visible_links(statements, monkeypatch, cls, method):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Loops").tags
    first, hidden, added = Tag.objects.using(pg.ALIAS).order_by("pk")[:3]
    original = getattr(cls, method)
    calls = []

    def visible(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        qs = self.queryset if cls is FlatValuesListIterable else self
        if qs.model is Tag and qs._iterable_class is FlatValuesListIterable:
            calls.append(get_ident())
            if method == "__iter__":
                return (pk for pk in result if pk != hidden.pk)
            if method == "_fetch_all":
                qs._result_cache = [pk for pk in qs._result_cache if pk != hidden.pk]
            else:
                self.queryset = qs.exclude(pk=hidden.pk)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(cls, method, visible)
        tags.set([added])
    assert set(tags.all()) == {hidden, added}
    tags.set([first, hidden])
    calls.clear()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(cls, method, visible)
            await tags.aset([added])
        assert {tag async for tag in tags.all()} == {hidden, added}
        assert calls and get_ident() not in calls
        return {"ok": True}

    check(api)


def test_many_set_does_not_use_application_async_iteration(statements, monkeypatch):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Loops").tags

    def unexpected(*args, **kwargs):
        raise AssertionError("Django's set() reads the existing primary keys synchronously")

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, "__aiter__", unexpected)
            await tags.aset([])
        assert not await tags.aexists()
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("clear", [False, True])
def test_many_set_rechecks_empty_add_after_deleting_links(statements, monkeypatch, clear):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Loops").tags
    execute = async_orm._Pool._execute_on

    def added(*objects, **kwargs):
        raise AssertionError("cannot call an application hook on a transaction lease")

    async def attach(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith("DELETE") and tags.through._meta.db_table in sql:
            monkeypatch.setattr(tags, "_add_base" if VERSION >= (6, 1) else "add", added)
        return result

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(async_orm._Pool, "_execute_on", attach)
            with pytest.raises(NotSupportedError):
                await tags.aset([], clear=clear)
        assert await tags.acount() == 2
        return {"ok": True}

    check(api)
