"""Compare expression planning with Django on the same PostgreSQL tables."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core.exceptions import FieldError
from django.db import connections
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value
from django.db.models.functions import Lower

from django_bolt import BoltAPI

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_native_aggregates import Sample, samples  # noqa: F401

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_arithmetic_aliases_and_projections_are_native(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = pg._posts().filter(pk__gte=1)
            named = posts.annotate(next_id=F("pk") + 1).order_by("pk")
            assert [v async for v in named.values_list("next_id", flat=True)[:8]] == [2, 3, 4]
            assert [(post.title, post.next_id) async for post in named] == [("Loops", 2), ("Lanes", 3), ("Pools", 4)]
            boosted = named.alias(score=2 * F("next_id")).annotate(points=F("score") - F("id"))
            assert [v async for v in boosted.order_by("-score").values("points", "title")][0] == {
                "points": 5,
                "title": "Pools",
            }
            post = await boosted.aget(title="Lanes")
            assert post.points == 4 and post.next_id == 3 and not hasattr(post, "score")
            assert post._state.db == pg.ALIAS and not post._state.adding
            values = posts.order_by("pk").values("title", original=F("title"), marker=Value("x%y"))
            assert await values.afirst() == {"original": "Loops", "title": "Loops", "marker": "x%y"}
            chunks = named.values_list("next_id", "title", named=True).aiterator(chunk_size=2)
            assert [row.next_id async for row in chunks] == [2, 3, 4]
        assert not calls, calls
        assert len(loop_selects) >= 5
        return {"ok": True}

    check(api)


def grouped():
    return (
        pg._posts()
        .exclude(pk=42)
        .values("published")
        .annotate(Count("id"), low=Min("title"), high=Max("title"), mean=Avg("id"), n=Count("author_id", distinct=True))
        .order_by("-n", "published")
    )


def test_grouped_annotations_keep_group_keys_and_param_order(on_loop, loop_selects):
    expected = list(grouped())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = grouped()
            rows = [row async for row in groups]
            assert rows == expected and list(rows[0]) == list(expected[0])
            assert all(type(row["mean"]) is float for row in rows)
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert [row async for row in groups.values_list("n", "published")] == [(2, True), (1, False)]
            assert await groups.all().acount() == 2
            assert await groups.all().aexists()
            assert await groups.afirst() == expected[0]
            assert await groups.alast() == expected[-1]
            assert await groups.aget(published=False) == expected[1]
        assert not calls, calls
        return {"ok": True}

    check(api)


def filtered():
    return (
        pg._posts()
        .filter(pk__lte=5)
        .values("published")
        .annotate(matches=Count("pk", filter=Q(title__startswith="L")), n=Count("*"))
        .filter(n__gt=1)
        .order_by("published")
    )


def test_aggregate_filter_and_having_bind_in_sql_order(on_loop, loop_selects):
    expected = list(filtered())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = filtered()
            assert [row async for row in groups] == expected == [{"published": True, "matches": 1, "n": 2}]
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert await groups.all().aexists()
            assert not await groups.filter(matches__gt=1).aexists()
            assert await groups.all().acount() == 1
        assert not calls, calls
        return {"ok": True}

    check(api)


def amounts():
    return (
        Sample.objects.using(pg.ALIAS)
        .values("label")
        .annotate(mean=Avg("score"), total=Sum("units"), ids=Sum("id"), count=Count("score"))
        .order_by("label")
    )


@pytest.mark.usefixtures("samples")
def test_grouped_converters_and_nulls(on_loop):
    expected = list(amounts())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = [row async for row in amounts()]
            assert rows == expected
            assert all(type(row["total"]) is int and type(row["ids"]) is Decimal for row in rows)
            assert all(row["mean"] is None or type(row["mean"]) is float for row in rows)
            assert [row async for row in amounts().values_list("total", flat=True)] == [r["total"] for r in expected]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_unsupported_extensions_replay_private_snapshots(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            target = F("pk")
            addend = Value(1)
            names = ["Loops", "Pools"]
            where = Q(title__in=names)
            base = pg._posts().annotate(next_id=target + addend).order_by("pk")
            groups = pg._posts().values("published").annotate(n=Count("pk", filter=where)).filter(n__gt=0)
            target.name = "missing"
            addend.value = 50
            names.clear()
            where.children.clear()
            assert [n async for n in base.values_list("next_id", flat=True)] == [2, 3, 4]
            assert await groups.aget(published=True) == {"published": True, "n": 2}
        assert not calls, calls
        # A Django-only expression resolves the original clone's inputs.
        lower = base.annotate(normalized=Lower("title"))
        assert [(p.next_id, p.normalized) async for p in lower] == [(2, "loops"), (3, "lanes"), (4, "pools")]
        assert [r async for r in groups.order_by("published").distinct()] == [{"published": True, "n": 2}]
        assert [r async for r in groups.all()] == [{"published": True, "n": 2}]
        with pytest.raises(ValueError, match="conflicts"):
            base.annotate(title=F("pk"))
        with pytest.raises(FieldError, match="Cannot select"):
            base.alias(private=F("pk")).values("private")
        with pytest.raises(FieldError, match="Cannot resolve"):
            base.annotate(unknown=F("missing") + 1)
        with pytest.raises(TypeError, match="alias"):
            base.annotate(F("pk") + 1)
        with pytest.raises(TypeError, match="unordered"):
            await groups.afirst()
        with django_calls() as calls:
            assert (await base.aget(next_id=2)).title == "Loops"
        assert not calls, calls
        return {"ok": True}

    check(api)


def related_groups():
    return (
        pg.Author.objects.using(pg.ALIAS)
        .values("name")
        .annotate(
            num=Count("posts__pk", distinct=True),
            published=Count("posts__pk", filter=Q(posts__published=True), distinct=True),
            labels=Count("posts__tags__name", distinct=True),
        )
        .order_by("-num", "name")
    )


def test_joined_expression_columns_and_filtered_aggregates(on_loop, loop_selects):
    expected = list(related_groups())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = related_groups()
            rows = [r async for r in groups]
            assert rows == expected
            assert rows[-1] == {"name": "Cy", "num": 0, "published": 0, "labels": 0}
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert await groups.all().acount() == 3
            assert await groups.filter(num__gt=1).aexists()
            assert (await groups.aget(name="Ada"))["labels"] == 2
            authors = pg.Author.objects.using(pg.ALIAS).annotate(posts_count=Count("posts__id")).order_by("pk")
            assert [(r.name, r.posts_count) async for r in authors] == [("Ada", 2), ("Bob", 1), ("Cy", 0)]
            by_title = pg._posts().order_by("pk")
            titles = by_title.annotate(writer=F("author__name"), next_id=F("pk") + F("author__pk"))
            assert [row.writer async for row in titles] == ["Ada", "Ada", "Bob"]
            assert [row async for row in titles.values("writer", "next_id")][2] == {"writer": "Bob", "next_id": 5}
            assert (await titles.aget(writer="Bob")).title == "Pools"
            expanded = by_title.annotate(step=F("id") + 2).filter(author__name="Ada")
            assert [value async for value in expanded.values_list("author__name", "step")] == [("Ada", 3), ("Ada", 4)]
            chained = expanded.annotate(labels=Count("tags__pk"))
            assert [row async for row in chained.values("labels", "step")] == [
                {"labels": 2, "step": 3},
                {"labels": 1, "step": 4},
            ]
        assert not calls, calls
        return {"ok": True}

    check(api)
