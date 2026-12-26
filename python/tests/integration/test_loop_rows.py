"""Exercise the loop's row builders with actual Django compilers and PostgreSQL rows."""

from __future__ import annotations

import threading

import pytest
from django.db import models
from django.db.models.signals import post_init, pre_init

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
loop_selects = pg.loop_selects

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_model_and_values_rows(on_loop, loop_selects):
    api = BoltAPI()
    tags = Tag.objects.using(pg.ALIAS).order_by("id")
    projection = tags.annotate(n=models.Value(42)).values("description", "n", "id", "name")
    expected = list(projection.all())

    @api.get("/rows")
    async def rows():
        objs = [tag async for tag in tags.all()]
        assert [tag.pk for tag in objs] == [row["id"] for row in expected]
        assert all(tag._state.db == pg.ALIAS and not tag._state.adding for tag in objs)
        assert all(not tag.get_deferred_fields() for tag in objs)
        assert len({id(tag._state) for tag in objs}) == len(objs)
        objs[0]._state.fields_cache["test"] = True
        assert not objs[1]._state.fields_cache
        deferred = [tag async for tag in tags.only("name")]
        assert all(tag.get_deferred_fields() == {"description"} for tag in deferred)
        assert len(loop_selects) == 2

        assert [row async for row in projection.all()] == expected
        chunks = [row async for row in projection.aiterator(chunk_size=8)]
        assert chunks == expected
        assert all(list(row) == list(expected[0]) for row in chunks)
        probes = pg.LoopProbe.objects.using(pg.ALIAS).values("built_on")
        assert all(row["built_on"] == threading.current_thread().name for row in [r async for r in probes])
        if hasattr(models, "FETCH_PEERS"):
            peers = [tag async for tag in tags.fetch_mode(models.FETCH_PEERS)]
            assert [ref() for ref in peers[0]._state.peers] == peers
            blocked = [tag async for tag in tags.fetch_mode(models.FETCH_RAISE)]
            assert all(tag._state.fetch_mode is models.FETCH_RAISE for tag in blocked)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/rows").json() == {"ok": True}


def test_model_hooks_change_after_cache_warmup(on_loop, monkeypatch):
    api = BoltAPI()
    events = []

    def before(sender, **kwargs):
        events.append("pre")

    def after(sender, instance, **kwargs):
        assert instance._state.adding and instance._state.db is None
        events.append("post")

    @api.get("/hooks")
    async def hooks():
        tags = Tag.objects.using(pg.ALIAS).order_by("id")
        expected = [tag.name async for tag in tags.all()]
        pre_init.connect(before, sender=Tag)
        post_init.connect(after, sender=Tag)
        try:
            assert [tag.name async for tag in tags.all()] == expected
            assert events == ["pre", "post"] * len(expected)
        finally:
            pre_init.disconnect(before, sender=Tag)
            post_init.disconnect(after, sender=Tag)

        original = Tag.__init__

        def init(self, *args, **kwargs):
            original(self, *args, **kwargs)
            self.name += "-init"

        with monkeypatch.context() as patch:
            patch.setattr(Tag, "__init__", init)
            assert [tag.name async for tag in tags.all()] == [name + "-init" for name in expected]

        from_db = Tag.from_db

        def custom(cls, *args, **kwargs):
            tag = from_db(*args, **kwargs)
            tag.name += "-custom"
            return tag

        with monkeypatch.context() as patch:
            patch.setattr(Tag, "from_db", classmethod(custom))
            assert [tag.name async for tag in tags.all()] == [name + "-custom" for name in expected]

        class Name:
            def __get__(self, instance, cls):
                return instance.__dict__["name"] if instance is not None else self

            def __set__(self, instance, value):
                instance.__dict__["name"] = value + "-descriptor"

        with monkeypatch.context() as patch:
            patch.setattr(Tag, "name", Name())
            assert [tag.name async for tag in tags.all()] == [name + "-descriptor" for name in expected]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/hooks").json() == {"ok": True}
