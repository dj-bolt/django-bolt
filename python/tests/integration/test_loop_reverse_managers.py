"""Verify stock reverse manager methods before and after the first pooled query."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db.models import ForeignKey

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("first", ["get", "count"])
def test_reverse_manager_cold_and_warm_reads(on_loop, handoffs, bridge, first):
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        handoffs.clear()
        for manager in (author.posts, author.posts.db_manager(pg.ALIAS)):

            def method(name, manager=manager):
                return sync_to_async(getattr(manager, name)) if bridge else getattr(manager, f"a{name}")

            if first == "count":
                assert await method("count")() == 2
            assert (await method("get")(title="Lanes")).author is author
            assert await method("count")() == 2
            assert await method("exists")()
            assert (await method("first")()).author is author
            assert (await method("last")()).author is author
            with pytest.raises(BlogPost.DoesNotExist):
                await method("get")(title="Pools")
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    "override", ["get_queryset", "_apply_rel_filters", "instance", "target_field", "prefetch", "unsaved"]
)
def test_reverse_manager_observes_overrides_after_a_warm_read(on_loop, handoffs, monkeypatch, override):
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        manager = author.posts
        count = sync_to_async(manager.count)
        assert await count() == 2
        handoffs.clear()
        if override == "unsaved":
            with pytest.raises(ValueError, match="primary key"):
                await sync_to_async(Author().posts.count)()
        elif override == "prefetch":
            cached = manager.all().filter(title="Loops")
            assert [row.title async for row in cached] == ["Loops"]
            author._prefetched_objects_cache = {"posts": cached}
            assert await count() == 1
        elif override == "target_field":
            calls = []
            target = ForeignKey.target_field

            def read_target(field):
                if field is manager.field:
                    calls.append(get_ident())
                return target.fget(field)

            monkeypatch.setattr(ForeignKey, "target_field", property(read_target))
            assert await count() == 2
            assert calls and calls[0] != get_ident()
        else:
            loop = get_ident()
            calls = []
            attr = "get_queryset" if override == "instance" else override
            previous = getattr(manager, attr)

            def changed(*args):
                calls.append(get_ident())
                return previous(*args).filter(title="Lanes")

            if override == "instance":
                monkeypatch.setattr(manager, attr, changed)
            else:
                monkeypatch.setattr(type(manager), attr, lambda _self, *args: changed(*args))
            assert await count() == 1
            assert len(calls) == 1 and calls[0] != loop
        assert handoffs == ["count"]
        return {"ok": True}

    check(api)
