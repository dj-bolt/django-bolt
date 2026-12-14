"""Check the deletion plan after connection setup and before custom lookups run."""

from __future__ import annotations

import threading

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import NotSupportedError
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import In
from django.db.models.signals import post_delete, pre_delete
from django.db.models.sql import DeleteQuery
from django.test import override_settings
from django.test.utils import register_lookup

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def deletes(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield
    async_orm.configure()


@pytest.mark.parametrize("instance", [True, False])
def test_new_delete_receivers_during_connection_setup(deletes, instance):
    api = BoltAPI()
    target = pg._probes().filter(label="a")
    if instance:
        target = target.get()
    events = []

    def record(signal, using, instance, **kwargs):
        events.append((signal, using, instance.label))

    def install(connection, **kwargs):
        if connection.alias == pg.ALIAS:
            pre_delete.connect(record, sender=pg.LoopProbe)
            post_delete.connect(record, sender=pg.LoopProbe)

    @api.get("/delete")
    async def delete():
        return {"count": (await target.adelete())[0]}

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            assert client.get("/delete").json() == {"count": 1}
    finally:
        connection_created.disconnect(install)
        pre_delete.disconnect(record, sender=pg.LoopProbe)
        post_delete.disconnect(record, sender=pg.LoopProbe)
    assert events == [(pre_delete, pg.ALIAS, "a"), (post_delete, pg.ALIAS, "a")]


def test_empty_custom_child_delete_keeps_parent_delete_and_worker(deletes):
    api = BoltAPI()
    calls = []

    class NoLinks(RelatedIn):
        def as_sql(self, compiler, connection):
            calls.append(threading.get_ident())
            raise EmptyResultSet

    @api.get("/cascade")
    async def cascade():
        tags = Tag.objects.using(pg.ALIAS).filter(name="unused-0")
        result = await tags.adelete()
        return {"result": result, "loop": threading.get_ident()}

    field = BlogPost.tags.through._meta.get_field("tag")
    with register_lookup(field, NoLinks), TestClient(api) as client:
        response = client.get("/cascade")
        assert response.status_code == 200, response.text
        data = response.json()
    assert data["result"] == [1, {Tag._meta.label: 1}]
    assert len(calls) == 1 and calls[0] != data["loop"]
    assert not Tag.objects.using(pg.ALIAS).filter(name="unused-0").exists()


def _empty_delete(monkeypatch, model):
    # Keep the stock lookups and compiler. Only the selected DELETE has an empty predicate.
    get_compiler = DeleteQuery.get_compiler
    execute = CursorWrapper.execute
    sent = []

    def compile_delete(query, *args, **kwargs):
        if query.model is model:
            query.set_empty()
        return get_compiler(query, *args, **kwargs)

    def record(cursor, sql, params=None):
        if cursor.db.alias == pg.ALIAS and sql.startswith("DELETE "):
            sent.append(sql)
        return execute(cursor, sql, params)

    monkeypatch.setattr(DeleteQuery, "get_compiler", compile_delete)
    monkeypatch.setattr(CursorWrapper, "execute", record)
    return sent


def test_empty_child_delete_keeps_parent_on_loop(deletes, monkeypatch):
    api = BoltAPI()
    sent = _empty_delete(monkeypatch, BlogPost.tags.through)
    tags = Tag.objects.using(pg.ALIAS)
    expected = tags.filter(name="unused-0").delete()
    assert expected == (1, {Tag._meta.label: 1})
    [parent_delete] = sent
    sent.clear()

    @api.get("/cascade")
    async def cascade():
        async with async_orm.atomic(pg.ALIAS):
            assert await tags.filter(name="unused-1").adelete() == expected
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/cascade").json() == {"ok": True}
    assert sent == [parent_delete]
    assert not tags.filter(name="unused-1").exists()


def test_empty_root_delete_defers_to_django_before_writing(deletes, monkeypatch):
    api = BoltAPI()
    sent = _empty_delete(monkeypatch, Tag)
    tags = Tag.objects.using(pg.ALIAS).filter(name="rust")
    links = BlogPost.tags.through.objects.using(pg.ALIAS)
    # Django adds the missing row count to the batch total and rolls back.
    with pytest.raises(TypeError) as expected:
        tags.delete()
    [child_delete] = sent
    sent.clear()

    @api.get("/cascade")
    async def cascade():
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError, match="fall back"):
                await tags.adelete()
            assert not sent
        with pytest.raises(TypeError) as actual:
            await tags.adelete()
        assert str(actual.value) == str(expected.value)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/cascade").json() == {"ok": True}
    assert sent == [child_delete]
    assert tags.exists() and links.count() == 5


@pytest.mark.parametrize("kind", ["queryset", "instance", "cascade"])
def test_delete_lookup_stays_on_worker(deletes, kind):
    api = BoltAPI()
    calls = []
    qs = Tag.objects.using(pg.ALIAS).filter(name="unused-0") if kind == "cascade" else pg._probes().filter(label="a")

    class NoRows(In):
        def as_sql(self, compiler, connection):
            calls.append(threading.get_ident())
            return "FALSE", ()

    @api.get("/lookup")
    async def delete():
        obj = qs.filter(pk__in=[1]) if kind == "queryset" else await qs.aget()
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError, match="fall back"):
                await obj.adelete()
        assert not calls
        return {"count": (await obj.adelete())[0], "loop": threading.get_ident()}

    with register_lookup(qs.model._meta.pk, NoRows), TestClient(api) as client:
        response = client.get("/lookup")
        assert response.status_code == 200, response.text
        data = response.json()
    assert data["count"] == 0
    assert len(calls) == 1 and calls[0] != data["loop"]
    assert qs.exists()
