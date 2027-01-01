"""Check pending reverse relation filters through real asgiref calls."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db import router
from django.db.models.fields.related_descriptors import ForwardManyToOneDescriptor
from django.db.models.fields.related_lookups import RelatedExact
from django.db.models.sql.query import Query
from django.test.utils import register_lookup

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_deferred_reverse_relation_preserves_the_loaded_parent(on_loop, handoffs):
    """Django applies a reverse manager's first filter only when a query needs it."""
    api = BoltAPI()

    @api.get("/read")
    async def read():
        author = await Author.objects.using(pg.ALIAS).aget(name="Ada")
        handoffs.clear()
        for manager in (author.posts, author.posts.db_manager(pg.ALIAS)):
            original = manager.all()
            rows = await sync_to_async(list)(original)
            assert sorted(row.title for row in rows) == ["Lanes", "Loops"]
            assert all(row.author is author for row in rows)
            assert original._result_cache == rows
            assert await sync_to_async(manager.all().count)() == 2
            assert await sync_to_async(manager.all().exists)()
            assert (await sync_to_async(manager.all().get)(title="Lanes")).author is author
            with pytest.raises(BlogPost.DoesNotExist):
                await sync_to_async(manager.all().get)(title="Pools")
        assert not handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("override", ["query", "descriptor", "router", "lookup"])
def test_pending_reverse_filter_observes_late_hooks(on_loop, handoffs, monkeypatch, override):
    api = BoltAPI()
    seen = []

    @api.get("/read")
    async def read():
        author = await Author.objects.using(pg.ALIAS).aget(name="Ada")
        await sync_to_async(list)(author.posts.all())
        query = author.posts.db_manager(pg.ALIAS).all()
        handoffs.clear()
        field = BlogPost._meta.get_field("author")

        class Changed(RelatedExact):
            def get_prep_lookup(self):
                seen.append(get_ident())
                return super().get_prep_lookup()

        if override == "lookup":
            with register_lookup(field, Changed):
                rows = await sync_to_async(list)(query)
        else:
            obj, name = {
                "query": (Query, "add_q"),
                "descriptor": (ForwardManyToOneDescriptor, "__set__"),
                "router": (router, "allow_relation"),
            }[override]
            original = getattr(obj, name)

            def changed(*args, **kwargs):
                seen.append(get_ident())
                return original(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(obj, name, changed)
                rows = await sync_to_async(list)(query)
        assert sorted(row.title for row in rows) == ["Lanes", "Loops"]
        assert seen and get_ident() not in seen and handoffs == ["list"]
        return {"ok": True}

    check(api)


def test_related_owner_changes_before_evaluation_stay_on_django(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        author = await authors.aget(name="Ada")
        other = await authors.aget(name="Bob")
        manager = author.posts.db_manager(pg.ALIAS)
        stale, invalid, mismatch = manager.all(), manager.all(), manager.all()
        key = author.pk
        handoffs.clear()
        author.pk = other.pk
        assert [item.title for item in await sync_to_async(list)(stale)] == ["Pools"]
        author.pk = None
        with pytest.raises(ValueError, match="saved"):
            await sync_to_async(list)(invalid)
        assert invalid._result_cache is None
        author.pk = key
        author._state.db = "default"
        with pytest.raises(ValueError, match="router prevents this relation"):
            await sync_to_async(list)(mismatch)
        assert handoffs == ["list"] * 3
        author._state.db = pg.ALIAS
        assert sorted(item.title for item in await sync_to_async(list)(invalid)) == ["Lanes", "Loops"]
        return {"ok": True}

    check(api)
