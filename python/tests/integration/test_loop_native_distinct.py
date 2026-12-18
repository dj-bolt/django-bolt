"""Exercise native DISTINCT queries and their Django controls on the same PostgreSQL data."""

from __future__ import annotations

import django
import pytest
from django.core.exceptions import FieldError
from django.db.models import Count, F, Min, Sum

from django_bolt import BoltAPI

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def distinct_queries():
    posts = pg._posts().order_by("id")
    joined = posts.filter(tags__name__in=["rust", "django"])
    visible = posts.values_list("published").distinct()
    return {
        "related projection": joined.values_list("id", "author__name").distinct(),
        "duplicate join": joined.distinct(),
        "hidden column": visible,
        "offset": visible[1:],
        "past last distinct value": visible[2:],
        "empty": visible[:0],
        "named": posts.distinct().values_list("published", named=True),
        "dictionary": posts.distinct().values("published"),
        "flat": posts.distinct().values_list("published", flat=True),
        "hidden related order": posts.order_by("tags__name", "id").distinct(),
        "foreign key": posts.order_by("author_id").values("author").distinct(),
        "related distinct on": posts.order_by("author__name", "-pk").distinct("author__name").values("title"),
        "group": posts.values("published").annotate(n=Count("pk")).order_by("published").distinct()[1:],
        "expression": posts.annotate(adjusted=F("id") + 4).values("adjusted").distinct()[1:],
        "distinct on alias": posts.annotate(adjusted=F("id") + 4).order_by("adjusted").distinct("adjusted")[1:],
    }


def test_distinct_projection_and_slice_parity(on_loop):
    expected = {name: (qs.count(), qs.exists(), list(qs)) for name, qs in distinct_queries().items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for name, qs in distinct_queries().items():
                count, exists, rows = expected[name]
                assert await qs.acount() == count, name
                assert await qs.aexists() is exists, name
                assert [row async for row in qs] == rows, name
            named = pg._posts().order_by("pk").values_list("published", named=True).distinct()
            assert [row.published async for row in named.aiterator(chunk_size=2)] == [True, False, True]
            related = pg._posts().select_related("author").order_by("author__name", "id").distinct()
            assert [row.author.name async for row in related] == ["Ada", "Ada", "Bob"]
        assert not calls, calls
        for name, qs in distinct_queries().items():
            assert qs.query.distinct
            assert [row async for row in qs] == expected[name][2], name
        return {"ok": True}

    check(api)


def summaries():
    base = pg._posts().filter(pk__gte=1).values("published").distinct()
    yield base, {"rows": Count("*"), "flags": Count("published")}
    # The same hidden id is needed for three different aggregates.
    yield base, {"rows": Count("*"), "total": Sum("id"), "first": Min("id"), "ids": Count("id", distinct=True)}
    yield base.order_by("title")[1:3], {"rows": Count("*")}
    yield base.order_by("id")[1:3], {"total": Sum("id"), "rows": Count("*")}
    yield base.filter(pk__in=[]), {"rows": Count("*"), "total": Sum("id")}
    yield pg._posts().values("tags__name").distinct(), {"rows": Count("*")}


def test_distinct_summary_parity(on_loop):
    expected = [qs.aggregate(**kwargs) for qs, kwargs in summaries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for (qs, kwargs), reference in zip(summaries(), expected, strict=True):
                assert await qs.aaggregate(**kwargs) == reference
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_distinct_on_preserves_winners_and_django_validation(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            winners = pg._posts().order_by("published", "-pk").distinct("published")
            assert await winners.acount() == 2
            assert (await winners.aget(published=True)).title == "Pools"
            indexed = await winners.ain_bulk(field_name="published")
            assert {k: p.title for k, p in indexed.items()} == {False: "Lanes", True: "Pools"}
            assert [p.title async for p in winners] == ["Lanes", "Pools"]
            assert await winners.distinct().acount() == 3
        assert not calls, calls
        assert winners.query.distinct_fields == ("published",)
        with pytest.raises(TypeError, match="slice"):
            pg._posts()[:1].distinct()
        with pytest.raises(FieldError):
            await pg._posts().distinct("unknown").acount()
        with pytest.raises(FieldError):
            await pg._posts().annotate(marker=F("id") + 1).distinct("marker").aexists()
        with pytest.raises(NotImplementedError, match="distinct"):
            await pg._posts().distinct("title").aaggregate(n=Count("id"))
        with pytest.raises(NotImplementedError, match="distinct"):
            await pg._posts().annotate(n=Count("id")).distinct("title").acount()
        with pytest.raises(TypeError, match="distinct"):
            await pg._posts().distinct("title").adelete()
        if django.VERSION >= (6, 1):
            with pytest.raises(TypeError, match="distinct"):
                await pg._posts().distinct("title").aupdate(title="updated")
        assert await pg._posts().acount() == 3
        return {"ok": True}

    check(api)


def test_distinct_on_mixed_instance_and_key_filters(on_loop):
    authors = pg.Author.objects.using(pg.ALIAS)
    ada, bob = authors.get(name="Ada"), authors.get(name="Bob")
    loops, pools = pg._posts().get(title="Loops"), pg._posts().get(title="Pools")
    rust, django_tag = pg.Tag.objects.using(pg.ALIAS).order_by("pk")[:2]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = pg._posts().order_by("id")
            choices = [bob.pk, ada, None, ada.pk]
            forward = posts.filter(author__in=choices).distinct()
            reverse = pg.Author.objects.using(pg.ALIAS).filter(posts__in=(loops.pk, pools)).order_by("name").distinct()
            many = posts.filter(tags__in=[django_tag, rust.pk]).distinct()
            choices.clear()
            ada.pk = bob.pk
            pools.pk = loops.pk
            assert [p.title async for p in forward] == ["Loops", "Lanes", "Pools"]
            assert [p.name async for p in reverse] == ["Ada", "Bob"]
            assert await many.acount() == 3
            assert [p.title async for p in many] == ["Loops", "Lanes", "Pools"]
        assert not calls, calls
        assert [p.title async for p in forward.order_by("-id")] == ["Pools", "Lanes", "Loops"]
        with pytest.raises(ValueError, match="must be saved"):
            posts.filter(author__in=[bob.pk, pg.Author()])
        with pytest.raises(ValueError, match="Must be"):
            posts.filter(author__in=[bob, rust])
        return {"ok": True}

    check(api)
