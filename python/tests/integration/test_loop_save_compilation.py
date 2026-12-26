"""Check save compilation and assignment of related objects on PostgreSQL."""

from __future__ import annotations

import threading

import pytest
from django.db import DatabaseError, NotSupportedError, connections, models
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def loop_writes(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


def test_save_empty_update_reports_zero_rows(loop_writes):
    api = BoltAPI()

    @api.get("/empty")
    async def save():
        tag = Tag(pk=2**63, name="outside integer range")
        error = getattr(Tag, "NotUpdated", DatabaseError)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(error, match="Forced update did not affect any rows"):
                await tag.asave(using=pg.ALIAS, force_update=True)
            with pytest.raises(error, match="Save with update_fields did not affect any rows"):
                await tag.asave(using=pg.ALIAS, update_fields=["name"])
            assert tag._state.adding and tag._state.db is None
            assert await Tag.objects.using(pg.ALIAS).filter(name="rust").aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/empty").json() == {"ok": True}


@pytest.fixture
def related(loop_writes):
    with isolate_apps():

        class Parent(models.Model):
            code = models.CharField(max_length=20, unique=True)

            class Meta:
                app_label = "save_compile"

        class Child(models.Model):
            parent = models.ForeignKey(Parent, to_field="code", on_delete=models.CASCADE)

            class Meta:
                app_label = "save_compile"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Parent)
            editor.create_model(Child)
        Parent.objects.using(pg.ALIAS).create(code="first")
        second = Parent.objects.using(pg.ALIAS).create(code="second")
        Child.objects.using(pg.ALIAS).create(parent_id="first")
        yield Parent, Child, second.pk


@pytest.mark.parametrize("operation", ["create", "get_or_create", "update_or_create", "update"])
def test_deferred_foreign_target_uses_django_before_assignment(related, operation):
    parent, child, key = related
    api = BoltAPI()

    async def write(qs, obj):
        if operation == "create":
            return await qs.acreate(parent=obj)
        if operation == "get_or_create":
            row, created = await qs.aget_or_create(pk=2, defaults={"parent": obj})
        elif operation == "update_or_create":
            row, created = await qs.aupdate_or_create(pk=2, create_defaults={"parent": obj})
        else:
            row, created = await qs.aupdate_or_create(
                pk=1, defaults={"parent": obj}, create_defaults={"parent_id": "first"}
            )
        assert created == (operation != "update")
        return row

    @api.get("/related")
    async def assign():
        parents = parent.objects.using(pg.ALIAS)
        children = child.objects.using(pg.ALIAS)
        obj = await parents.only("id").aget(pk=key)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError):
                await write(children, obj)
            assert obj.get_deferred_fields() == {"code"}
        row = await write(children, obj)
        assert (await children.aget(pk=row.pk)).parent_id == "second"
        assert not obj.get_deferred_fields()
        # A loaded target must remain eligible inside a loop transaction.
        async with async_orm.atomic(pg.ALIAS):
            loaded, created = await children.aget_or_create(pk=3, defaults={"parent": obj})
            assert created and loaded.parent_id == "second"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/related").json() == {"ok": True}


class Description:
    def __init__(self):
        self.calls = []

    def __str__(self):
        self.calls.append(threading.get_ident())
        return Tag.objects.using(pg.ALIAS).get(name="rust").name


@pytest.mark.parametrize("operation", ["create", "save", "get_or_create", "update_or_create", "update"])
def test_value_conversion_can_query_once_on_django_thread(loop_writes, operation):
    api = BoltAPI()

    @api.get("/convert")
    async def convert():
        tags = Tag.objects.using(pg.ALIAS)
        value = Description()
        if operation == "create":
            obj = await tags.acreate(name="new", description=value)
        elif operation == "save":
            obj = Tag(name="new", description=value)
            await obj.asave(using=pg.ALIAS)
        elif operation == "get_or_create":
            obj, created = await tags.aget_or_create(name="new", defaults={"description": value})
            assert created
        elif operation == "update_or_create":
            obj, created = await tags.aupdate_or_create(name="new", defaults={"description": value})
            assert created
        else:
            obj, created = await tags.aupdate_or_create(
                name="rust", defaults={"description": value}, create_defaults={}
            )
            assert not created
        assert len(value.calls) == 1 and value.calls[0] != threading.get_ident()
        assert (await tags.aget(pk=obj.pk)).description == "rust"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/convert").json() == {"ok": True}


def test_upsert_checks_implicit_field_default_before_starting_the_insert(loop_writes):
    api = BoltAPI()
    value = Description()

    with isolate_apps():

        class Label(models.Model):
            description = models.TextField(default=value)

            class Meta:
                app_label = "save_compile"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Label)

        @api.get("/default")
        async def create():
            labels = Label.objects.using(pg.ALIAS)
            obj, created = await labels.aget_or_create(pk=1)
            assert created and (await labels.aget(pk=obj.pk)).description == "rust"
            assert len(value.calls) == 1 and value.calls[0] != threading.get_ident()
            return {"ok": True}

        with TestClient(api) as client:
            assert client.get("/default").json() == {"ok": True}
