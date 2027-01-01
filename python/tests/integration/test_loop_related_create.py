"""Create and upsert through Django's reverse FK and many-to-many managers."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db import IntegrityError
from django.db.backends.signals import connection_created
from django.db.models.signals import m2m_changed, pre_save
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct, test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = test_loop_direct.handoffs
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_reverse_fk_create_and_scoped_upsert(statements, handoffs):
    api = BoltAPI()
    owner = Author.objects.using(pg.ALIAS).get(name="Bob")
    posts = owner.posts

    @api.get("/read")
    async def read():
        handoffs.clear()
        first = await posts.acreate(title="New", content="first", author=None)
        assert first.author is owner and first._state.db == pg.ALIAS
        # A post with this title belongs to another author.
        post, created = await posts.aget_or_create(title="Lanes", defaults={"content": "second"})
        assert created and post.author is owner
        same, created = await posts.aget_or_create(title="Lanes")
        assert not created and same == post and same.author is owner
        params = {"title": "Updated", "defaults": {"content": "later"}, "create_defaults": {"content": "initial"}}
        post, created = await posts.aupdate_or_create(**params)
        assert created and post.author is owner and post.content == "initial"
        same, created = await posts.aupdate_or_create(**params)
        assert not created and same == post and same.content == "later"
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)
    assert posts.get(title="Updated").content == "later"
    assert BlogPost.objects.using(pg.ALIAS).filter(title="Lanes").count() == 2


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_many_create_and_link_only_new_rows(statements, handoffs):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags

    @api.get("/read")
    async def read():
        handoffs.clear()
        first = await tags.acreate(name="new")
        assert first._state.db == pg.ALIAS
        tag, created = await tags.aget_or_create(name="other")
        assert created
        same, created = await tags.aget_or_create(pk=tag.pk, through_defaults={"unused": 1})
        assert not created and same == tag
        params = {"name": "third", "defaults": {"description": "later"}, "create_defaults": {"description": "first"}}
        tag, created = await tags.aupdate_or_create(**params)
        assert created and tag.description == "first"
        same, created = await tags.aupdate_or_create(**params)
        assert not created and same == tag and same.description == "later"
        # A unique row outside this relation must not be returned or linked.
        with pytest.raises(IntegrityError):
            await tags.aget_or_create(name="django")
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)
    assert set(tags.values_list("name", flat=True)) == {"rust", "new", "other", "third"}
    assert tags.get(name="third").description == "later"


@pytest.mark.parametrize("late", [False, True])
def test_many_link_failure_does_not_replay_or_roll_back_target(statements, handoffs, late):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    events = []

    def reject(sender, action, using, **kwargs):
        events.append((action, using))
        raise ValueError("invalid link")

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            m2m_changed.connect(reject, sender=tags.through)

    @api.get("/read")
    async def read():
        handoffs.clear()
        if late:
            connection_created.connect(install)
        else:
            m2m_changed.connect(reject, sender=tags.through)
        with pytest.raises(ValueError, match="invalid link"):
            await tags.acreate(name="unlinked")
        assert len(handoffs) == 1
        assert ("create" in handoffs) is not late
        return {"ok": True}

    try:
        check(api)
    finally:
        connection_created.disconnect(install)
        m2m_changed.disconnect(reject, sender=tags.through)
    assert events == [("pre_add", pg.ALIAS)]
    assert Tag.objects.using(pg.ALIAS).get(name="unlinked")
    assert not tags.filter(name="unlinked").exists()


def test_relation_targets_and_links_share_the_outer_atomic_lease(statements, handoffs):
    api = BoltAPI()
    owner = Author.objects.using(pg.ALIAS).get(name="Bob")

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(RuntimeError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                first = await owner.posts.acreate(title="First")
                tag = await first.tags.acreate(name="new")
                other, created = await tag.posts.aget_or_create(title="Second", defaults={"author_id": owner.pk})
                assert created
                same, created = await owner.posts.aupdate_or_create(title="Second", defaults={"published": True})
                assert not created and same == other and same.published
                assert await tag.posts.acount() == 2
                raise RuntimeError("abort")
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)
    assert not owner.posts.filter(title__in=("First", "Second")).exists()
    assert not Tag.objects.using(pg.ALIAS).filter(name="new").exists()


@pytest.mark.parametrize("many", [False, True])
def test_relation_routing_and_prefetch_order(statements, handoffs, many):
    api = BoltAPI()
    if many:
        owner = BlogPost.objects.using(pg.ALIAS).prefetch_related("tags").get(title="Lanes")
        manager, cache, values = owner.tags, "tags", {"name": "routed"}
    else:
        owner = Author.objects.using(pg.ALIAS).prefetch_related("posts").get(name="Bob")
        manager, cache, values = owner.posts, "posts", {"title": "routed"}
    routes = []

    class Router:
        def db_for_write(self, model, **hints):
            routes.append((model, hints, cache in owner._prefetched_objects_cache, get_ident()))
            return pg.ALIAS

    @api.get("/read")
    async def read():
        handoffs.clear()
        assert cache in owner._prefetched_objects_cache
        obj = await manager.acreate(**values)
        assert obj._state.db == pg.ALIAS
        assert cache not in owner._prefetched_objects_cache
        assert routes[0][:3] == (BlogPost, {"instance": owner}, many)
        assert all(route[-1] != get_ident() for route in routes)
        assert handoffs == ["create"]
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        check(api)
    assert manager.filter(**values).count() == 1


def test_related_manager_hooks_and_wrong_arguments_stay_with_django(statements, handoffs):
    api = BoltAPI()
    posts = Author.objects.using(pg.ALIAS).get(name="Bob").posts
    copy = posts.db_manager
    calls = []

    def db_manager(alias):
        calls.append(("copy", get_ident()))
        assert alias == pg.ALIAS
        return copy(alias)

    def default():
        calls.append(("default", get_ident()))
        return "from worker"

    posts.db_manager = db_manager

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(TypeError):
            await sync_to_async(posts.create)("positional")
        post = await posts.acreate(title="Custom")
        tag, created = await post.tags.aget_or_create(name="custom", defaults={"description": default})
        assert created and tag.description == "from worker"
        assert [name for name, _ in calls] == ["copy", "default"]
        assert all(thread != get_ident() for _, thread in calls)
        assert handoffs == ["create", "create", "get_or_create"]
        return {"ok": True}

    check(api)
    assert posts.get(title="Custom").tags.get(name="custom").description == "from worker"


def test_reverse_fk_late_save_receiver_runs_once_on_worker(statements, handoffs):
    api = BoltAPI()
    owner = Author.objects.using(pg.ALIAS).get(name="Bob")
    calls = []

    def receive(instance, using, **kwargs):
        assert instance.author is owner and using == pg.ALIAS
        calls.append(get_ident())
        instance.title = "Renamed"

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            pre_save.connect(receive, sender=BlogPost)

    @api.get("/read")
    async def read():
        handoffs.clear()
        connection_created.connect(install)
        try:
            # The initial SELECT opens the connection before Django saves the post.
            post, created = await owner.posts.aget_or_create(title="Before")
        finally:
            connection_created.disconnect(install)
            pre_save.disconnect(receive, sender=BlogPost)
        assert created and post.title == "Renamed"
        assert len(calls) == 1 and calls[0] != get_ident()
        assert len(handoffs) == 1
        return {"ok": True}

    check(api)
    assert owner.posts.get(title__in=("Before", "Renamed")).title == "Renamed"
