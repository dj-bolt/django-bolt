"""Async writes through both sides of Django's generated many-to-many manager."""

from __future__ import annotations

from inspect import signature
from threading import get_ident

import pytest
from django.db import IntegrityError, NotSupportedError, connections, models, transaction
from django.db.backends.signals import connection_created
from django.db.models.signals import m2m_changed
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct, test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = test_loop_direct.handoffs
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_many_writes_through_both_managers(statements, handoffs, reverse):
    api = BoltAPI()
    if reverse:
        owner = Tag.objects.using(pg.ALIAS).prefetch_related("posts").get(name="django")
        manager = owner.posts
        first, second, third = BlogPost.objects.using(pg.ALIAS).order_by("pk")
    else:
        owner = BlogPost.objects.using(pg.ALIAS).prefetch_related("tags").get(title="Lanes")
        manager = owner.tags
        first, second, third = Tag.objects.using(pg.ALIAS).order_by("pk")[:3]
    assert set(manager.all()) == ({first, third} if reverse else {first})

    @api.get("/read")
    async def read():
        async def members():
            return {key async for key in manager.values_list("pk", flat=True)}

        handoffs.clear()
        assert await manager.aadd(first, second, second.pk) is None
        assert manager.prefetch_cache_name not in owner._prefetched_objects_cache
        assert await members() == ({first.pk, second.pk, third.pk} if reverse else {first.pk, second.pk})
        assert await manager.aremove(second.pk, second, third) is None
        assert await members() == {first.pk}
        assert await manager.aset([first, third, first.pk]) is None
        assert await members() == {first.pk, third.pk}
        assert await manager.aset([second], clear=True) is None
        assert await members() == {second.pk}
        assert await manager.aclear() is None
        assert await members() == set()
        assert not handoffs, handoffs
        assert sum(sql.startswith("INSERT") for sql in statements) == 3
        assert sum(sql.startswith("DELETE") for sql in statements) == 3
        return {"ok": True}

    check(api)


def test_many_writes_share_lease_and_restore_removed_links(statements, handoffs):
    api = BoltAPI()
    post = BlogPost.objects.using(pg.ALIAS).get(title="Lanes")
    tags = post.tags
    first, second, third = Tag.objects.using(pg.ALIAS).order_by("pk")[:3]

    @api.get("/read")
    async def read():
        async def members():
            return {key async for key in tags.values_list("pk", flat=True)}

        handoffs.clear()
        with pytest.raises(RuntimeError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                await tags.aadd(second)
                assert await members() == {first.pk, second.pk}
                await tags.aset([second, third])
                assert await members() == {second.pk, third.pk}
                await tags.aremove(second)
                assert await members() == {third.pk}
                await tags.aclear()
                assert not await members()
                raise RuntimeError("abort")
        assert await members() == {first.pk}
        with pytest.raises(IntegrityError):
            await tags.aset([99999], clear=True)
        assert await members() == {first.pk}
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_many_empty_inputs_and_commit_callbacks(statements, handoffs):
    api = BoltAPI()
    posts = BlogPost.objects.using(pg.ALIAS).prefetch_related("tags")
    added, removed, cleared = list(posts.order_by("pk"))
    callbacks = []

    @api.get("/read")
    async def read():
        handoffs.clear()
        async with async_orm.atomic(pg.ALIAS):
            await added.tags.aadd()
            await removed.tags.aremove()
            await cleared.tags.aset([])
            assert all("tags" not in post._prefetched_objects_cache for post in (added, removed, cleared))
            assert await added.tags.acount() == 2
            assert await removed.tags.acount() == 1
            assert not await cleared.tags.aexists()
            await async_orm.on_commit(lambda: callbacks.append("committed"), using=pg.ALIAS)
            assert not callbacks
            assert not handoffs
        assert callbacks == ["committed"]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("late", [False, True])
def test_many_preserves_signals_and_on_commit_after_lease_preparation(statements, handoffs, late):
    api = BoltAPI()
    post = BlogPost.objects.using(pg.ALIAS).get(title="Lanes")
    manager = post.tags
    first, second = Tag.objects.using(pg.ALIAS).order_by("pk")[:2]
    events = []
    callback_threads = []

    def receiver(instance, model, reverse, using, action, pk_set, **kwargs):
        assert instance is post and model is Tag and not reverse and using == pg.ALIAS
        assert connections[using].in_atomic_block
        callback_threads.append(get_ident())
        events.append((action, pk_set))
        if action == "post_add":
            transaction.on_commit(lambda: events.append(("commit", pk_set)), using=using)

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            m2m_changed.connect(receiver, sender=manager.through)

    @api.get("/read")
    async def read():
        handoffs.clear()
        if late:
            connection_created.connect(install)
        else:
            m2m_changed.connect(receiver, sender=manager.through)
        try:
            await manager.aadd(first, second, second)
            await manager.aremove(first)
            await manager.aclear()
            assert events == [
                ("pre_add", {second.pk}),
                ("post_add", {second.pk}),
                ("commit", {second.pk}),
                ("pre_remove", {first.pk}),
                ("post_remove", {first.pk}),
                ("pre_clear", None),
                ("post_clear", None),
            ]
            assert callback_threads and get_ident() not in callback_threads
            assert handoffs == ["add", "remove", "clear"]
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await manager.aadd(first)
                assert not await manager.aexists()
            assert len(events) == 7
        finally:
            connection_created.disconnect(install)
            m2m_changed.disconnect(receiver, sender=manager.through)
        return {"ok": True}

    check(api)


def test_many_router_uses_owner_hints_and_preserves_relation_rejection(statements, handoffs):
    api = BoltAPI()
    owner = BlogPost.objects.using(pg.ALIAS).prefetch_related("tags").get(title="Lanes")
    tag = Tag.objects.using(pg.ALIAS).get(name="django")
    manager = owner.tags
    routes = []

    class Router:
        def db_for_write(self, model, **hints):
            if model is manager.through:
                assert hints == {"instance": owner}
                assert "tags" not in owner._prefetched_objects_cache
                routes.append(get_ident())
            return pg.ALIAS

        def allow_relation(self, left, right, **hints):
            assert left is tag and right is owner
            routes.append(get_ident())
            return False

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(ValueError, match="Cannot add"):
            await manager.aadd(tag)
        assert handoffs == ["add"]
        assert routes and get_ident() not in routes
        assert not await manager.filter(pk=tag.pk).aexists()
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        check(api)


@pytest.mark.parametrize("late", [False, True])
def test_many_set_snapshots_targets_before_opening_transaction(statements, handoffs, late):
    api = BoltAPI()
    post = BlogPost.objects.using(pg.ALIAS).get(title="Lanes")
    manager = post.tags
    first, second, third = Tag.objects.using(pg.ALIAS).order_by("pk")[:3]
    targets = [second, first]
    events = []

    def receiver(action, **kwargs):
        events.append((action, get_ident()))

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            targets[:] = [third]
            if late:
                m2m_changed.connect(receiver, sender=manager.through)

    @api.get("/read")
    async def read():
        handoffs.clear()
        connection_created.connect(install)
        try:
            await manager.aset(targets, clear=True)
        finally:
            connection_created.disconnect(install)
            m2m_changed.disconnect(receiver, sender=manager.through)
        assert targets == [third]
        assert {key async for key in manager.values_list("pk", flat=True)} == {first.pk, second.pk}
        if late:
            assert events and all(thread != get_ident() for _, thread in events)
        else:
            assert not handoffs
        return {"ok": True}

    check(api)


@isolate_apps("django_bolt")
def test_many_custom_through_defaults_execute_once_in_the_worker(statements, handoffs):
    api = BoltAPI()

    class Node(models.Model):
        edges = models.ManyToManyField("self", symmetrical=False, through="Edge", related_name="incoming")

        class Meta:
            app_label = "django_bolt"

    class Edge(models.Model):
        left = models.ForeignKey(Node, related_name="+", on_delete=models.CASCADE)
        right = models.ForeignKey(Node, related_name="+", on_delete=models.CASCADE)
        weight = models.IntegerField()

        class Meta:
            app_label = "django_bolt"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Node)
        editor.create_model(Edge)
    first, second, third = Node.objects.using(pg.ALIAS).bulk_create([Node(), Node(), Node()])
    calls = []

    def weight():
        calls.append(get_ident())
        return 77

    @api.get("/read")
    async def read():
        handoffs.clear()
        await first.edges.aadd(second, third, through_defaults={"weight": weight})
        assert handoffs == ["add"]
        assert len(calls) == 1 and get_ident() not in calls
        assert [w async for w in Edge.objects.using(pg.ALIAS).values_list("weight", flat=True)] == [77, 77]
        return {"ok": True}

    check(api)


@isolate_apps("django_bolt")
def test_many_symmetrical_relationships(statements, handoffs):
    api = BoltAPI()

    class Node(models.Model):
        peers = models.ManyToManyField("self")

        class Meta:
            app_label = "django_bolt"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Node)
    first, second, third = Node.objects.using(pg.ALIAS).bulk_create([Node(), Node(), Node()])

    @api.get("/read")
    async def read():
        handoffs.clear()
        await first.peers.aadd(first, second, second.pk)
        assert await first.peers.acount() == 2 and await second.peers.acount() == 1
        await second.peers.aset([third])
        assert await first.peers.acount() == 1 and await third.peers.acount() == 1
        await third.peers.aremove(second)
        assert not await second.peers.aexists()
        await first.peers.aclear()
        assert not await first.peers.aexists()
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("stage", ["SELECT", "DELETE"])
def test_many_late_signals_before_and_after_first_write(statements, handoffs, monkeypatch, stage):
    api = BoltAPI()
    manager = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    first, second = Tag.objects.using(pg.ALIAS).order_by("pk")[:2]
    events = []
    execute = async_orm._Pool._execute_on

    def receiver(action, **kwargs):
        events.append((action, get_ident()))

    async def attach(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith(stage) and manager.through._meta.db_table in sql:
            m2m_changed.connect(receiver, sender=manager.through)
        return result

    @api.get("/read")
    async def read():
        handoffs.clear()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(async_orm._Pool, "_execute_on", attach)
                if stage == "SELECT":
                    await manager.aset([second])
                    assert handoffs == ["set"]
                    assert [name for name, _ in events] == ["pre_remove", "post_remove", "pre_add", "post_add"]
                    assert all(thread != get_ident() for _, thread in events)
                else:
                    with pytest.raises(NotSupportedError):
                        await manager.aset([second])
                    assert not events and not handoffs
        finally:
            m2m_changed.disconnect(receiver, sender=manager.through)
        assert not any(sql.startswith("INSERT") for sql in statements)
        assert [key async for key in manager.values_list("pk", flat=True)] == [
            second.pk if stage == "SELECT" else first.pk
        ]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("attribute", ["__signature__", "__wrapped__"])
def test_many_never_inspects_application_signature(statements, handoffs, monkeypatch, attribute):
    api = BoltAPI()
    manager = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    tag = Tag.objects.using(pg.ALIAS).get(name="django")

    @api.get("/read")
    async def read():
        await manager.aadd(tag)
        handoffs.clear()

        def changed(self, *ignored):
            pass

        override = signature(changed) if attribute == "__signature__" else changed
        monkeypatch.setattr(type(manager).remove, attribute, override, raising=False)
        await manager.aremove(tag)
        assert not await manager.filter(pk=tag.pk).aexists()
        assert handoffs == ["remove"]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["_get_default", "get_default", "get_pk_value_on_save"])
def test_many_checks_generated_key_hooks_before_constructing_links(statements, handoffs, monkeypatch, method):
    api = BoltAPI()
    manager = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    first, second = Tag.objects.using(pg.ALIAS).order_by("pk")[:2]
    key = manager.through._meta.pk
    calls = []

    def cached():
        calls.append(get_ident())
        return None

    @api.get("/read")
    async def read():
        await manager.aadd(first)
        handoffs.clear()
        if method == "_get_default":
            monkeypatch.setitem(vars(key), method, cached)
        else:
            original = getattr(type(key), method)

            def observe(field, *args):
                if field is key:
                    calls.append(get_ident())
                return original(field, *args)

            monkeypatch.setattr(type(key), method, observe)
        await manager.aadd(second)
        assert calls and get_ident() not in calls
        assert handoffs == ["add"]
        assert await manager.acount() == 2
        return {"ok": True}

    check(api)
