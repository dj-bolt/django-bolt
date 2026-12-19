"""The bound manager methods and their QuerySet counterparts can select different tables."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db.models import Prefetch, QuerySet
from django.test.utils import register_lookup

from django_bolt import BoltAPI
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("reverse", [False, True])
def test_bound_many_to_many_reads(on_loop, handoffs, reverse):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    tag = Tag.objects.using(pg.ALIAS).get(name="rust")
    manager = tag.posts if reverse else post.tags
    item = post if reverse else tag
    expected = list(manager.all())
    first, last = manager.first(), manager.last()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for source in (manager, manager.db_manager(pg.ALIAS)):
            handoffs.clear()
            assert await sync_to_async(source.count)() == len(expected)
            assert await sync_to_async(source.exists)()
            assert await sync_to_async(source.get)(pk=item.pk) == item
            assert await sync_to_async(source.first)() == first
            assert await sync_to_async(source.last)() == last
            with pytest.raises(source.model.DoesNotExist):
                await sync_to_async(source.get)(pk=-1)
            assert not handoffs, handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("selected", ["rust", "missing"])
def test_bound_many_to_many_uses_prefetched_rows(on_loop, handoffs, selected):
    tags = Tag.objects.using(pg.ALIAS).filter(name=selected)
    post = BlogPost.objects.using(pg.ALIAS).prefetch_related(Prefetch("tags", queryset=tags)).get(title="Loops")
    expected = list(post.tags.all())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        handoffs.clear()
        assert await sync_to_async(post.tags.count)() == len(expected)
        assert await sync_to_async(post.tags.exists)() is bool(expected)
        assert not handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("override", ["target", "prefetch", "through", "base_instance", "lookup", "sticky"])
def test_bound_many_to_many_respects_changed_hooks(on_loop, handoffs, monkeypatch, override):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    manager = post.tags
    tag = Tag.objects.using(pg.ALIAS).get(name="rust")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        count = sync_to_async(manager.count)
        assert await count() == 2
        handoffs.clear()
        calls = []
        loop = get_ident()
        if override == "target":

            def constrained(self):
                calls.append(get_ident())
                return self.through.objects.using(pg.ALIAS).none()

            monkeypatch.setattr(type(manager), "constrained_target", property(constrained))
            assert await count() == 0
        elif override == "prefetch":
            cache = manager.all().filter(name="rust")

            def prefetched(self):
                calls.append(get_ident())
                return cache

            monkeypatch.setattr(type(manager), "get_prefetch_cache", prefetched)
            assert await count() == 1
        elif override == "through":
            base = manager.through._base_manager
            original = type(base).get_queryset

            def changed(self):
                calls.append(get_ident())
                return original(self).none()

            monkeypatch.setattr(type(base), "get_queryset", changed)
            assert await count() == 0
        elif override == "base_instance":
            base = manager.through._base_manager
            previous = base.db_manager

            def changed(*args, **kwargs):
                calls.append(get_ident())
                return previous(*args, **kwargs)

            monkeypatch.setattr(base, "db_manager", changed)
            assert await count() == 2
        elif override == "lookup":
            field = manager.source_field

            class Changed(field.get_lookup("exact")):
                def get_prep_lookup(self):
                    calls.append(get_ident())
                    return super().get_prep_lookup()

            with register_lookup(field, Changed):
                assert await count() == 2
        else:
            original = QuerySet._next_is_sticky

            def changed(self):
                calls.append(get_ident())
                return original(self)

            monkeypatch.setattr(QuerySet, "_next_is_sticky", changed)
            assert await sync_to_async(manager.get)(pk=tag.pk) == tag
        assert calls and loop not in calls
        assert handoffs == ["get" if override == "sticky" else "count"]
        return {"ok": True}

    check(api)


def test_bound_many_to_many_routes_with_owner_snapshot(on_loop, handoffs):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    manager = post.tags
    other = manager.db_manager("default")
    expected = manager.count()
    assert other.count() == expected
    api = BoltAPI()

    @api.get("/read")
    async def read():
        handoffs.clear()
        assert await sync_to_async(other.count)() == expected
        post.pk += 100
        assert await sync_to_async(manager.count)() == expected
        assert handoffs == ["count", "count"]
        return {"ok": True}

    check(api)
