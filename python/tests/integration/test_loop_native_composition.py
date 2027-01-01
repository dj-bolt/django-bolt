"""Exercise native SQL plans that combine projections, relations, annotation and writes."""

from __future__ import annotations

import pytest
from django.db import connections, models
from django.db.models import F

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_columns as columns
from . import test_loop_native_writes as writes
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
entries = columns.entries
record = writes.record
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


class Chapter(models.Model):
    entry = models.ForeignKey(columns.Entry, on_delete=models.CASCADE, null=True)
    rank = models.IntegerField()
    summary = models.JSONField(null=True)

    class Meta:
        app_label = "native_columns"


@pytest.fixture
def chapters(entries):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Chapter)
    rows = Chapter.objects.using(pg.ALIAS)
    for i, entry in enumerate([*entries, None]):
        rows.create(entry=entry, rank=i, summary={"n": [i]} if i else None)
    return rows.order_by("rank")


def test_json_on_both_sides_of_an_outer_join(chapters):
    expected = list(chapters.values_list("entry__part", "summary", "entry__data"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            items = Chapter.objects.using(pg.ALIAS).order_by("rank")
            selected = items.select_related("entry")
            results = [obj async for obj in selected.aiterator(chunk_size=2)]
            projection = items.values_list("entry__part", "summary", "entry__data")
            assert [row async for row in projection] == expected
            assert (await items.filter(entry__document="doc/1.txt").aget()).summary == expected[1][1]
        for obj, (part, summary, data) in zip(results, expected, strict=True):
            assert obj.summary == summary
            assert "entry" in obj._state.fields_cache
            if obj.entry_id is None:
                assert obj.entry is None
            else:
                assert obj.entry.part == part and obj.entry.data == data
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_json_on_annotated_models_and_reordered_columns(chapters):
    expected = list(chapters.annotate(plus=F("rank") + 1).values_list("plus", "summary", "rank"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = Chapter.objects.using(pg.ALIAS).order_by("rank").annotate(plus=F("rank") + 1)
            assert [(obj.plus, obj.summary, obj.rank) async for obj in rows] == expected
            assert [row async for row in rows.values_list("plus", "summary", "rank")] == expected
            assert (await rows.values("summary", "plus").aget(rank=2)) == {"summary": expected[2][1], "plus": 3}
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_join_and_annotation_filters_survive_write_and_rollback(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        root = await rows.acreate(label="owner")
        first = await rows.acreate(label="first", owner=root, count=1)
        other = await rows.acreate(label="other", count=7)
        with django_calls() as calls:
            related = rows.filter(owner__label="owner")
            annotated = rows.annotate(plus=F("count") + 1).filter(plus=3)
            assert not await annotated.aexists() and await related.acount() == 1
        assert not calls, calls
        with pytest.raises(RuntimeError, match="roll back"):
            async with async_orm.atomic(pg.ALIAS):
                assert await related.aupdate(count=F("count") + 1) == 1
                assert await annotated.aupdate(active=True) == 1
                assert (await related.aget()).active is True
                assert (await annotated.adelete())[0] == 1
                assert await rows.acount() == 2
                raise RuntimeError("roll back")
        assert (await related.aget()).count == 1 and await rows.acount() == 3
        first.count = other.count = 11
        assert await related.abulk_update([first, other], ["count"]) == 1
        assert (await rows.aget(pk=other.pk)).count == 7
        assert (await related.aget()).count == 11
        assert (await related.adelete())[0] == 1
        assert [x async for x in rows.order_by("pk")] == [root, other]
        return {"ok": True}

    writes.run(api)


def test_json_offsets_include_annotations_before_related_objects(chapters):
    expected = list(chapters.values_list("rank", "summary", "entry__data", "entry__part"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = Chapter.objects.using(pg.ALIAS).order_by("rank")
        with django_calls() as calls:
            for query in (
                rows.select_related("entry").annotate(score=F("rank") + 2),
                rows.annotate(score=F("rank") + 2).select_related("entry"),
            ):
                actual = [
                    (obj.score - 2, obj.summary, obj.entry and obj.entry.data, obj.entry and obj.entry.part)
                    async for obj in query
                ]
                assert actual == expected
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_column_comparison_preserves_json_conversion_and_fallback(chapters):
    expected = list(chapters.filter(rank__lt=F("pk")).values_list("rank", "summary"))
    matching = list(chapters.filter(summary=F("summary")).values_list("summary", flat=True))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = Chapter.objects.using(pg.ALIAS).order_by("rank")
        with django_calls() as calls:
            ranked = rows.filter(rank__lt=F("pk"))
            assert [row async for row in ranked.values_list("rank", "summary")] == expected
            assert [(obj.rank, obj.summary) async for obj in ranked] == expected
        assert not calls, calls
        same = rows.filter(summary=F("summary")).values_list("summary", flat=True)
        assert [item async for item in same] == matching
        return {"ok": True}

    check(api)
