"""QuerySet operands use the inner query's own fields, filters and limits."""

from __future__ import annotations

import pytest
from django.db.models import Count, Q, Window
from django.db.models.functions import RowNumber

from django_bolt import BoltAPI
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def queries():
    authors = Author.objects.using(pg.ALIAS).order_by("name")
    posts = pg._posts().order_by("title")
    published = posts.filter(published=True, title__contains="oo").values("author_id")
    ada = authors.filter(name="Ada")
    # Django only permits exact with a single-row slice. IN preserves
    # inner ordering when sliced, otherwise it clears ordering.
    yield posts.filter(author=authors[:1])
    yield posts.filter(author=authors[1:2])
    yield posts.filter(author__exact=authors.exclude(name="Ada")[:1])
    yield posts.filter(author_id=ada.values("pk")[:1]).values_list("title")
    yield posts.filter(author__in=ada).values("title")
    yield posts.exclude(author__in=ada).values_list("title", flat=True)
    yield authors.filter(pk__in=published)
    yield authors.filter(pk__in=published[1:2])
    yield posts.filter(author__name__in=ada.values_list("name", flat=True))
    yield posts.filter(author__in=authors.filter(pk__in=published))
    # Bind indexes count filters, independent of interleaved plan steps.
    inner = ada.order_by("pk").exclude(name="Bob").values("pk").filter(name__in=["Ada", "Cy"])
    yield posts.filter(author__in=inner)
    yield posts.filter(Q(author__in=ada) | Q(title__endswith="s"), published=True)
    yield posts.filter(~Q(author_id__in=ada) & Q(title="Pools"))
    yield posts.filter(author__in=authors.filter(pk__in=[]))
    yield posts.exclude(author__in=authors.filter(pk__in=[]))


def test_native_subquery_results_and_replay_match_django(on_loop):
    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for i, (qs, (count, exists, rows)) in enumerate(zip(queries(), expected, strict=True)):
                assert await qs.acount() == count, i
                assert await qs.aexists() == exists, i
                assert [row async for row in qs] == rows, i
                assert not calls, (i, calls)
        for qs, (_, _, rows) in zip(queries(), expected, strict=True):
            _ = qs.query
            assert [row async for row in qs] == rows
        return {"ok": True}

    check(api)


def test_subquery_is_a_snapshot_and_never_evaluated_independently(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = ["Ada"]
        inner = Author.objects.using(pg.ALIAS).filter(name__in=names)
        outer = pg._posts().filter(author__in=inner).order_by("title").values_list("title", flat=True)
        names.append("Bob")
        # Mutations to the original public Query must not change the RHS.
        inner.query.clear_where()
        with django_calls() as calls:
            assert await outer.aaggregate(count=Count("title")) == {"count": 2}
            assert [row async for row in outer] == ["Lanes", "Loops"]
        assert not calls, calls
        assert inner._result_cache is None
        replay = outer.all()
        _ = replay.query
        assert [row async for row in replay] == ["Lanes", "Loops"]
        return {"ok": True}

    check(api)


def test_django_validates_the_subquery_before_any_sql(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        with pytest.raises(ValueError, match="limited to one"):
            pg._posts().filter(author=authors[:2])
        with pytest.raises(ValueError, match="selected fields"):
            pg._posts().filter(author__in=authors.values("name", "email"))
        with pytest.raises(ValueError, match="Cannot use QuerySet"):
            pg._posts().filter(author=pg._posts()[:1])
        with pytest.raises(ValueError, match="different databases"):
            await pg._posts().filter(author__in=authors.using("another")).acount()
        return {"ok": True}

    check(api)


def test_window_filters_and_distinct_subqueries_keep_their_public_columns(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = pg._posts()
            position = Window(RowNumber(), partition_by="author_id", order_by="title")
            first = posts.alias(position=position).filter(position=1).order_by("title")
            assert await first.acount() == 2
            assert [row async for row in first.values("title")[1:]] == [{"title": "Pools"}]
            assert [(row.title, row.author.name) async for row in first.select_related("author")] == [
                ("Lanes", "Ada"),
                ("Pools", "Bob"),
            ]
            # The inner ORDER BY column isn't part of the IN lookup key.
            first_author = posts.order_by("title").values("author_id").distinct()[:1]
            authors = Author.objects.using(pg.ALIAS).filter(pk__in=first_author)
            assert [row.name async for row in authors] == ["Ada"]
        assert calls["SQLCompiler.as_sql"] == 0
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 4
        return {"ok": True}

    check(api)
