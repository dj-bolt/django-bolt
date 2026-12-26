"""Django reverse foreign-key writes through a real async Bolt endpoint."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db import NotSupportedError, connections, models
from django.db.models.signals import post_save
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct, test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = test_loop_direct.handoffs
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.fixture
def family(statements):
    with isolate_apps("django_bolt"):

        class Node(models.Model):
            parent = models.ForeignKey("self", models.CASCADE, null=True, related_name="children")

            class Meta:
                app_label = "django_bolt"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Node)
        nodes = Node.objects.using(pg.ALIAS)
        owner, other = nodes.bulk_create([Node(), Node()])
        first, second, third = nodes.bulk_create([Node(parent=owner), Node(parent=owner), Node(parent=other)])
        yield owner, first, second, third


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_nullable_reverse_bulk_methods(family, handoffs):
    api = BoltAPI()
    owner, first, second, third = family
    children = owner.children

    @api.get("/read")
    async def read():
        async def members():
            return {pk async for pk in children.values_list("pk", flat=True)}

        handoffs.clear()
        assert await children.aadd(third, third) is None
        assert third.parent is owner and third._state.db == pg.ALIAS
        assert await members() == {first.pk, second.pk, third.pk}
        assert await children.aremove(first, first) is None
        assert first.parent is owner  # remove() updates the database only.
        assert await members() == {second.pk, third.pk}
        assert await children.aset([first, second, second]) is None
        assert await members() == {first.pk, second.pk}
        assert await children.aset((third,), clear=True) is None
        assert await members() == {third.pk}
        assert await children.aclear() is None
        assert await members() == set()
        await children.aadd()
        await children.aremove()
        await children.aset([])
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_non_nullable_set_only_adds_members(statements, handoffs):
    api = BoltAPI()
    owner = Author.objects.using(pg.ALIAS).get(name="Ada")
    third = BlogPost.objects.using(pg.ALIAS).get(title="Pools")

    @api.get("/read")
    async def read():
        handoffs.clear()
        await owner.posts.aset([third], clear=True)
        await owner.posts.aset([])
        assert third.author is owner
        assert await owner.posts.acount() == 3
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_reverse_bulk_changes_follow_transaction_rollback(family, handoffs):
    api = BoltAPI()
    owner, first, second, third = family

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(RuntimeError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                await owner.children.aset([third])
                assert await owner.children.aget() == third
                await owner.children.aremove(third)
                await owner.children.aadd(second)
                await owner.children.aclear()
                assert not await owner.children.aexists()
                with pytest.raises(NotSupportedError):
                    await owner.children.aadd(first, bulk=False)
                raise RuntimeError("abort")
        assert {obj async for obj in owner.children.all()} == {first, second}
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_reverse_preserves_worker_validation_cache_and_save_hooks(family, handoffs):
    api = BoltAPI()
    owner, first, _, third = family
    node = type(owner)
    saved = []
    prefetched = node.objects.using(pg.ALIAS).prefetch_related("children").get(pk=owner.pk)
    deferred = node.objects.using(pg.ALIAS).only("pk").get(pk=first.pk)
    unsaved = node()

    def record(sender, instance, **kwargs):
        saved.append((instance, get_ident()))

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(node.DoesNotExist):
            await owner.children.aremove(third)
        with pytest.raises(ValueError, match="isn't saved"):
            await prefetched.children.aadd(third, unsaved)
        assert "children" not in prefetched._prefetched_objects_cache
        assert third.parent is prefetched and unsaved.parent is prefetched
        assert await owner.children.acount() == 2
        with pytest.raises(TypeError):
            await sync_to_async(owner.children.clear)(first)
        await owner.children.aremove(deferred)
        assert deferred.parent_id == owner.pk
        await owner.children.aadd(first, bulk=False)
        assert handoffs == ["remove", "add", "clear", "remove", "add"]
        assert len(saved) == 1 and saved[0][0] is first and saved[0][1] != get_ident()
        handoffs.clear()
        await owner.children.aclear()
        assert not handoffs and len(saved) == 1
        return {"ok": True}

    post_save.connect(record, sender=node)
    try:
        check(api)
    finally:
        post_save.disconnect(record, sender=node)


@pytest.mark.parametrize("where", ["field", "class"])
def test_reverse_observes_live_relation_and_routing_hooks(family, handoffs, monkeypatch, where):
    api = BoltAPI()
    owner, first, second, third = family
    manager = owner.children
    field = manager.field
    original = field.get_instance_value_for_fields
    calls = []

    def inspect_values(instance, fields):
        calls.append((instance, get_ident()))
        return original(instance, fields)

    class WriteRouter:
        def db_for_write(self, model, **hints):
            calls.append((hints["instance"], get_ident()))
            return pg.ALIAS

    @api.get("/read")
    async def read():
        handoffs.clear()
        await manager.aadd(third)
        with monkeypatch.context() as patch:
            if where == "field":
                patch.setattr(field, "get_instance_value_for_fields", inspect_values)
            else:
                patch.setattr(models.ForeignKey, "get_instance_value_for_fields", staticmethod(inspect_values))
            await manager.aremove(first)
        assert [obj for obj, _ in calls] == [owner, first]
        with override_settings(DATABASE_ROUTERS=[WriteRouter()]):
            await manager.aremove(second)
        assert handoffs == ["remove", "remove"]
        assert calls[-1][0] is owner and all(thread != get_ident() for _, thread in calls)
        assert await manager.aget() == third
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("stage", ["SELECT", "UPDATE"])
def test_reverse_set_checks_live_hooks_before_each_write(family, handoffs, monkeypatch, stage):
    api = BoltAPI()
    owner, first, second, third = family
    manager = owner.children
    original = manager.add
    execute = async_orm._Pool._execute_on
    batch = [third]
    calls = []

    def add(*objects, **kwargs):
        calls.append((objects, get_ident()))
        return original(*objects, **kwargs)

    async def attach(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith(stage) and manager.model._meta.db_table in sql:
            batch.clear()
            monkeypatch.setattr(manager, "add", add)
        return result

    @api.get("/read")
    async def read():
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(async_orm._Pool, "_execute_on", attach)
            if stage == "SELECT":
                await manager.aset(batch)
                assert handoffs == ["set"]
                assert len(calls) == 1 and calls[0][0] == (third,) and calls[0][1] != get_ident()
            else:
                with pytest.raises(NotSupportedError):
                    await manager.aset(batch)
                assert not calls and not handoffs
        expected = {third} if stage == "SELECT" else {first, second}
        assert {obj async for obj in owner.children.all()} == expected
        return {"ok": True}

    check(api)
