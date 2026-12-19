"""Models with columns that require Django can still project other columns."""

from __future__ import annotations

import json
import threading
from contextlib import nullcontext

import django
import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.models import Count, Q, Sum

from django_bolt import BoltAPI, _orm_native
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.integration.test_loop_native import check, django_calls
from tests.test_models import Author

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres

decodes = []


class Decoder(json.JSONDecoder):
    def decode(self, data, **kwargs):
        decodes.append(data)
        result = super().decode(data, **kwargs)
        if isinstance(result, dict):
            result["decoded"] = True
        return result


class Mixed(models.Model):
    payload = models.JSONField(null=True, decoder=Decoder)
    code = models.CharField(max_length=20)
    attachment = models.FileField(unique=True)
    score = models.IntegerField()
    owner = models.ForeignKey(Author, on_delete=models.CASCADE, related_name="+")
    key = models.BigAutoField(primary_key=True)

    class Meta:
        # Only the PostgreSQL fixture creates this table. Keep its JSONField
        # out of system checks for the project's default SQLite database.
        app_label = "native_partial"
        ordering = ("-score",)


@pytest.fixture
def sample(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Mixed)
    owner = Author.objects.using(pg.ALIAS).get(name="Ada")
    manager = Mixed.objects.using(pg.ALIAS)
    one = manager.create(code="red", payload={"color": "a"}, score=3, owner=owner, attachment="b.txt")
    two = manager.create(code="blue", payload={"color": "b"}, score=7, owner=owner, attachment="a.txt")
    decodes.clear()
    return one, two


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_native_reads_without_a_decoder_or_file_descriptor(sample, loop_selects):
    one, two = sample
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = Mixed.objects.using(pg.ALIAS).filter(owner_id=one.owner_id)
            assert (await rows.values_list("score", "code", named=True).afirst()).score == 7
            assert await rows.acount() == 2
            assert await rows[:1].acount() == 1
            assert await rows[1:].aexists()
            assert await rows.acontains(one)
            assert not await rows.filter(pk__in=[]).aexists()
            assert await rows.aaggregate(Sum("score"), total=Count("*")) == {"score__sum": 10, "total": 2}
            assert await rows.values("code", "pk").afirst() == {"code": "blue", "pk": two.pk}
            assert await rows.values("code", "owner_id").aget(pk=one.pk) == {"code": "red", "owner_id": one.owner_id}
            assert await rows.values_list("score", flat=True).aget(code="blue") == 7
            assert [r async for r in rows.order_by("pk").values_list("score", "code")] == [(3, "red"), (7, "blue")]
            assert await rows.exclude(Q(score__lte=5) | Q(code="no")).values_list("code", flat=True).alast() == "blue"
        assert not calls, calls
        assert not decodes, decodes
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 11
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_full_and_partial_projections_preserve_django_converters(sample):
    one, two = sample
    api = BoltAPI()
    source = Mixed.objects.using(pg.ALIAS).order_by("key")
    projected = list(source.values())
    as_list = list(source.values_list())
    assert projected[0]["payload"] == {"color": "a", "decoded": True}
    decodes.clear()

    @api.get("/read")
    async def read():
        def rows():
            return Mixed.objects.using(pg.ALIAS).order_by("key")

        unprojected = rows()
        assert not _orm_native.direct(unprojected, rows=True)
        for terminal in ("all", "get", "first", "last"):
            assert _orm_native.compile_select(unprojected, connections[pg.ALIAS], terminal) is None
        obj = await unprojected.aget(pk=one.pk)
        assert obj.payload == {"color": "a", "decoded": True}
        assert obj.attachment.name == "b.txt" and obj.attachment.instance is obj
        assert len(decodes) == 1
        assert [o.payload async for o in rows().aiterator(chunk_size=1)] == [row["payload"] for row in projected]
        assert [o.payload for o in await sync_to_async(list)(rows())] == [row["payload"] for row in projected]
        assert [o.payload for o in (await rows().ain_bulk()).values()] == [row["payload"] for row in projected]
        assert (await rows().select_related("owner").afirst()).owner.name == "Ada"
        assert await rows().filter(payload__color="b").values_list("code", flat=True).aget() == "blue"
        assert await rows().filter(attachment__startswith="b").values_list("score", flat=True).aget() == 3

        def flat_all(q):
            with (
                pytest.warns(PendingDeprecationWarning, match="Calling values_list")
                if django.VERSION >= (6, 1)
                else nullcontext()
            ):
                return q.values_list(flat=True)

        with django_calls() as calls:
            files = rows().values_list("attachment", flat=True)
            assert _orm_native.is_plan(files)
            assert [path async for path in files] == ["b.txt", "a.txt"]
            assert not calls, calls

        for factory, expected in (
            (lambda q: q.values(), projected),
            (lambda q: q.values_list(), as_list),
            (lambda q: q.values_list(named=True), as_list),
            (lambda q: q.values("code").values(), projected),
            (lambda q: q.values_list("key").values_list(), as_list),
            (flat_all, [r[0] for r in as_list]),
            (lambda q: q.values("payload"), [{"payload": r["payload"]} for r in projected]),
            (lambda q: q.values("payload", "code"), [{"payload": r["payload"], "code": r["code"]} for r in projected]),
            (lambda q: q.values_list("payload__color", flat=True), ["a", "b"]),
        ):
            with django_calls() as calls:
                qs = factory(rows())
                assert not _orm_native.is_plan(qs)
                actual = [row async for row in qs]
            assert calls and actual == expected, (calls, actual, expected)
        with django_calls() as calls:
            owners = rows().values_list("owner__name", flat=True)
            assert [name async for name in owners] == ["Ada", "Ada"]
        assert not calls, calls
        if django.VERSION >= (6, 1):
            assert await rows().values("code").ain_bulk(field_name="attachment") == {
                "a.txt": {"code": "blue"},
                "b.txt": {"code": "red"},
            }
        assert len(decodes) >= 7
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_native_queries_skip_unrelated_application_field(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = pg._probes().filter(label__in=("a", "b"))
            assert _orm_native.is_plan(rows)
            assert await rows.acount() == 2
            assert await rows.filter(label="a").aexists()
            assert await rows.aaggregate(n=Count("label")) == {"n": 2}
            assert await rows.values_list("label", flat=True).alast() == "b"
            assert [r async for r in rows.order_by("pk").values("label")] == [{"label": "a"}, {"label": "b"}]
            totals = rows.values("label").annotate(n=Count("pk")).order_by("label")
            assert [r async for r in totals] == [{"label": "a", "n": 1}, {"label": "b", "n": 1}]
        assert not calls, calls
        assert len(loop_selects) == 6

        # A full model or a projection touching the custom field still needs Django.
        assert not _orm_native.direct(rows, rows=True)
        for qs in (rows.values(), rows.values_list("built_on"), rows.filter(built_on=""), rows.order_by("built_on")):
            assert not _orm_native.is_plan(qs)
        assert not _orm_native.is_plan(rows.annotate(source=models.F("built_on")))
        with pytest.raises(ValueError, match="conflicts with a field"):
            rows.annotate(built_on=models.F("label"))
        # Bolt runs Django's from_db_value() on the handler for these async reads.
        owner = threading.current_thread().name
        assert (await rows.aget(label="a")).built_on == owner
        assert await rows.values_list("built_on", flat=True).aget(label="a") == owner
        return {"ok": True}

    check(api)
