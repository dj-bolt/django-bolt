"""Django reverse-FK per-row saves through the PostgreSQL event loop."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import IntegrityError, connections, models
from django.test.utils import isolate_apps

from django_bolt import BoltAPI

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

        class Item(models.Model):
            parent = models.ForeignKey("self", models.CASCADE, related_name="children", null=True)
            label = models.CharField(unique=True, max_length=30)
            updated = models.DateTimeField(auto_now=True)

            class Meta:
                app_label = "django_bolt"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Item)
        rows = Item.objects.using(pg.ALIAS)
        owner, other = rows.bulk_create([Item(label="owner"), Item(label="other")])
        first, second, third = rows.bulk_create([Item(parent=other, label=name) for name in ("a", "b", "c")])
        yield owner, first, second, third


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_reverse_saves_all_fields_but_unlinks_only_the_fk(family, statements, handoffs):
    api = BoltAPI()
    owner, first, second, third = family
    children = owner.children
    rows = type(owner).objects.using(pg.ALIAS)
    original = first.updated
    first.label = "changed"

    @api.get("/read")
    async def read():
        handoffs.clear()
        await children.aadd(first, second, first, bulk=False)
        assert first.parent is owner and first.updated > original
        assert sum(sql.startswith("UPDATE") for sql in statements) == 3
        first.label = "unsaved"
        await children.aremove(first, first, bulk=False)
        assert first.parent is owner
        stored = await rows.aget(pk=first.pk)
        assert stored.parent_id is None and stored.label == "changed" and stored.updated == first.updated
        await children.aset([third], bulk=False, clear=True)
        assert await children.aget() == third and third.parent is owner
        assert (await rows.aget(pk=second.pk)).updated == second.updated
        await children.aset([first, third], bulk=False)
        await children.aclear(bulk=False)
        assert not await children.aexists()
        assert (await rows.aget(pk=first.pk)).updated == first.updated
        assert sum(sql.startswith("UPDATE") for sql in statements) == 9
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_reverse_save_error_preserves_assignment_order_and_rolls_back(family, handoffs):
    api = BoltAPI()
    owner, first, second, third = family
    second.label = first.label
    other = third.parent

    @api.get("/read")
    async def read():
        handoffs.clear()
        with pytest.raises(IntegrityError):
            await owner.children.aadd(first, second, third, bulk=False)
        assert first.parent is owner and second.parent is owner and third.parent is other
        assert not await owner.children.aexists()
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


def test_reverse_custom_save_stays_on_worker(family, handoffs, monkeypatch):
    api = BoltAPI()
    owner, first, second, third = family
    model = type(owner)
    original = model.save
    calls = []

    def save(self, **kwargs):
        calls.append((self.pk, kwargs, get_ident()))
        return original(self, **kwargs)

    @api.get("/read")
    async def read():
        handoffs.clear()
        await owner.children.aadd(first, bulk=False)
        with monkeypatch.context() as patch:
            patch.setattr(model, "save", save)
            await owner.children.aadd(second, third, bulk=False)
            await owner.children.aremove(first, bulk=False)
        assert handoffs == ["add", "remove"]
        assert [pk for pk, _, _ in calls] == [second.pk, third.pk, first.pk]
        assert calls[-1][1] == {"update_fields": ["parent"]}
        assert all(thread != get_ident() for _, _, thread in calls)
        return {"ok": True}

    check(api)


@isolate_apps("django_bolt")
def test_reverse_saves_with_nullable_relation_and_default_accessor(statements, handoffs):
    api = BoltAPI()

    class Owner(models.Model):
        class Meta:
            app_label = "django_bolt"

    class Child(models.Model):
        owner = models.ForeignKey(Owner, models.CASCADE, null=True)

        class Meta:
            app_label = "django_bolt"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Owner)
        editor.create_model(Child)
    parent = Owner.objects.using(pg.ALIAS).create()
    rows = Child.objects.using(pg.ALIAS)

    @api.get("/read")
    async def read():
        child = await rows.acreate()
        handoffs.clear()
        await parent.child_set.aadd(child, bulk=False)
        assert await parent.child_set.aget() == child
        await parent.child_set.aset([child], clear=True, bulk=False)
        assert await parent.child_set.aget() == child
        await parent.child_set.aclear(bulk=False)
        assert not await parent.child_set.aexists()
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)
