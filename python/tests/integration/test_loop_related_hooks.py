"""Custom hooks around Django's generated related managers and their QuerySets."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db.backends.signals import connection_created
from django.db.models import Manager, QuerySet

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("source", ["queryset", "reverse", "many", "late"])
def test_get_or_create_does_not_call_an_async_get_override(statements, monkeypatch, source):
    api = BoltAPI()
    tags = Tag.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    if source == "reverse":
        manager = Author.objects.using(pg.ALIAS).get(name="Ada").posts
        values = {"title": "Loops"}
        unrelated = posts.get(title="Pools")
    else:
        manager = tags if source == "queryset" else posts.get(title="Lanes").tags
        values = {"name": "rust"}
        unrelated = tags.get(name="django")
    expected = manager.get_or_create(**values)
    assert not expected[1] and expected[0] != unrelated
    calls = []

    async def get(self, **kwargs):
        calls.append(kwargs)
        return unrelated

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            patch.setattr(QuerySet, "aget", get)

    @api.get("/read")
    async def read():
        if source == "late":
            connection_created.connect(install)
        else:
            patch.setattr(QuerySet, "aget", get)
        try:
            # Django calls get(), never aget(), even on a retry.
            assert await manager.aget_or_create(**values) == expected
            assert QuerySet.aget is get and not calls
        finally:
            connection_created.disconnect(install)
        return {"ok": True}

    with monkeypatch.context() as patch:
        check(api)


@pytest.mark.parametrize("hook", ["__getnewargs__", "__getnewargs_ex__"])
def test_related_manager_inherited_copy_hooks_run_once_on_worker(statements, monkeypatch, hook):
    api = BoltAPI()
    manager = Author.objects.using(pg.ALIAS).get(name="Ada").posts
    calls = []

    def args(self):
        if type(self) is type(manager):
            calls.append(get_ident())
        return () if hook == "__getnewargs__" else ((), {})

    @api.get("/read")
    async def read():
        patch.setattr(Manager, hook, args, raising=False)
        post = await manager.acreate(title="Inherited")
        assert post.author is manager.instance and post._state.db == pg.ALIAS
        assert len(calls) == 1 and get_ident() not in calls
        return {"ok": True}

    with monkeypatch.context() as patch:
        check(api)
    assert manager.filter(title="Inherited").count() == 1


def test_get_or_create_does_not_bind_custom_get_on_the_loop(statements, monkeypatch):
    api = BoltAPI()
    tags = Tag.objects.using(pg.ALIAS)
    expected = tags.get(name="rust")
    original = QuerySet.get
    calls = []

    class Get:
        def __get__(self, instance, cls):
            calls.append((instance is not None, get_ident()))
            return original.__get__(instance, cls)

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, "get", Get())
            assert await tags.aget_or_create(name="rust") == (expected, False)
        assert [bound for bound, _ in calls].count(True) == 1
        assert all(thread != get_ident() for _, thread in calls)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["aupdate", "adelete", "abulk_create"])
def test_related_writes_do_not_bind_replaced_async_methods(statements, monkeypatch, method):
    api = BoltAPI()
    owner = Author.objects.using(pg.ALIAS).get(name="Ada")
    post = BlogPost.objects.using(pg.ALIAS).get(title="Pools")
    tag = Tag.objects.using(pg.ALIAS).create(name="added")

    class AsyncHook:
        def __get__(self, instance, cls):
            raise AssertionError(f"Django's synchronous relation helper never uses {method}")

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, method, AsyncHook())
            if method == "aupdate":
                await owner.posts.aadd(post)
            elif method == "adelete":
                await post.tags.aclear()
            else:
                await post.tags.aadd(tag)
        return {"ok": True}

    check(api)
    if method == "aupdate":
        assert owner.posts.filter(pk=post.pk).exists()
    elif method == "adelete":
        assert not post.tags.exists()
    else:
        assert post.tags.filter(pk=tag.pk).exists()
