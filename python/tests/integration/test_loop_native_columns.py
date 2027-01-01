"""PostgreSQL projections with ordinary JSON, file and image columns."""

from __future__ import annotations

import json
from contextlib import nullcontext

import django
import pytest
from django.db import connections, models
from django.db.models.signals import post_init

from django_bolt import BoltAPI
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.integration.test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


class Entry(models.Model):
    data = models.JSONField(null=True)
    part = models.JSONField(null=True)
    document = models.FileField()
    picture = models.ImageField()

    class Meta:
        app_label = "native_columns"


@pytest.fixture
def entries(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)
    manager = Entry.objects.using(pg.ALIAS)
    for i, value in enumerate(({"x": ["猫", 2**79, -3.45, None]}, [True, {"n": False}], None, "hello", 23, False)):
        manager.create(data=value, part={"x": value}, document=f"doc/{i}.txt", picture=f"{i}.png")
    return manager.order_by("pk")


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_json_and_file_results_match_django(entries, loop_selects):
    expected = list(entries.values())
    pairs = list(entries.values_list("part", "pk", "data"))
    named = list(entries.values_list("data", "document", named=True))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(Entry) as calls:
            items = Entry.objects.using(pg.ALIAS).order_by("pk")
            objects = [obj async for obj in items]
            assert [obj async for obj in items.values()] == expected
            assert [obj async for obj in items.values_list("part", "pk", "data")] == pairs
            flat = items.values_list("data", flat=True)
            assert [obj async for obj in flat.aiterator(chunk_size=2)] == [item["data"] for item in expected]
            projected = [row async for row in items.values_list("data", "document", named=True)]
            assert type(projected[0]) is type(named[0]) and projected == named
            assert (await items.values("data").aget(document="doc/1.txt"))["data"] == expected[1]["data"]
            assert await items.filter(data__isnull=True).acount() == 1
        assert not calls, calls
        for item, obj in zip(expected, objects, strict=True):
            assert item["data"] == obj.data and item["part"] == obj.part
            assert obj._state.db == pg.ALIAS and not obj._state.adding
            assert item["document"] == obj.document.name and obj.document.instance is obj
            assert item["picture"] == obj.picture.name and obj.picture.instance is obj
        objects[0].data["x"].append("changed")
        assert objects[0].part == expected[0]["part"]
        assert objects[0].data != expected[0]["data"]
        assert len(loop_selects) >= 6
        return {"ok": True}

    check(api)


def test_json_null_and_transforms_use_django_semantics(entries):
    def warning():
        if django.VERSION >= (6, 1):
            return pytest.warns(PendingDeprecationWarning, match="right-hand side of an exact lookup on JSONField")
        return nullcontext()

    with warning():
        expected = list(entries.filter(data=None).values())
    assert not expected and entries.filter(data__isnull=True).count() == 1
    keys = list(entries.values_list("part__x", flat=True))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        items = Entry.objects.using(pg.ALIAS).order_by("pk")
        with warning():
            assert [row async for row in items.filter(data=None).values()] == expected
        assert [row async for row in items.values_list("part__x", flat=True)] == keys
        with django_calls(Entry) as calls:
            assert [row.pk async for row in items.filter(data__isnull=True)] == [3]
        assert not calls
        return {"ok": True}

    check(api)


def test_late_decoder_on_stream_uses_fetched_values_once(entries, monkeypatch):
    expected = list(entries.values_list("part", flat=True))
    decoded = []

    class Custom(json.JSONDecoder):
        def decode(self, data, **kwargs):
            decoded.append(data)
            return {"custom": super().decode(data, **kwargs)}

    seen = []

    def observe(instance, **kwargs):
        seen.append(instance.pk)

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(Entry) as calls:
            rows = Entry.objects.using(pg.ALIAS).order_by("pk").aiterator(chunk_size=1)
            first = await anext(rows)
        assert first.part == expected[0] and not calls
        monkeypatch.setattr(Entry._meta.get_field("part"), "decoder", Custom)
        post_init.connect(observe, sender=Entry)
        try:
            assert [item.part async for item in rows] == [{"custom": d} for d in expected[1:]]
        finally:
            post_init.disconnect(observe, sender=Entry)
        assert seen == [2, 3, 4, 5, 6] and len(decoded) == 5
        return {"ok": True}

    check(api)
