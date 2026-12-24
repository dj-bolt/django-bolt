"""Arithmetic annotations that Django resolved before the read keep their SQL, types and live operands."""

from __future__ import annotations

import pytest
from django.db import connections, models
from django.db.models import Count, Exists, F, OuterRef, Value
from django.db.models.expressions import Col, CombinedExpression

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_native_aggregates import Metric, metrics  # noqa: F401

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop


def compile_rows(rows):
    return _orm_native.compile_select(rows, connections[pg.ALIAS], "all", private=True)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_resolved_annotation_sql_and_types(metrics):  # noqa: F811
    items = Metric.objects.using(pg.ALIAS).filter(pk__gt=0)
    authors = Author.objects.using(pg.ALIAS).filter(pk__lte=99, name__gt="A%_")
    prepared = [
        authors.annotate(score=F("pk") + 1).values("id", "score"),
        authors.annotate(score=F("pk") + 1).values("score", "name"),
        authors.annotate(score=F("pk") + 1, twice=F("score") * 2).values_list("twice", "score", "id"),
        authors.annotate(score=F("pk") + 1).values_list("score", flat=True),
        authors.annotate(score=F("pk") + 1).values_list("name", "score", named=True),
        authors.annotate(score=F("pk") + 1).values("name"),
        authors.values("name").annotate(score=5 - F("pk")),
        authors.annotate(score=(F("pk") + 2) * (F("id") - 3) % 7),
        authors.annotate(power=F("pk") ** 2, half=F("pk") / 2.5).values("power", "half"),
        authors.annotate(score=F("pk") + 1).order_by("-name")[1:3],
        authors.values_list("id", flat=True).annotate(score=F("pk") + 1),
        items.annotate(result=F("amount") + F("amount")).values("pk", "result"),
        items.annotate(result=F("amount") * 2),
    ]
    expected = [rows.query.get_compiler(using=pg.ALIAS).as_sql() for rows in prepared]
    fresh = [rows.all() for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (sql, params) in zip(fresh, expected, strict=True):
            query = rows.query
            snapshot = vars(query).copy()
            compiled = compile_rows(rows)
            assert compiled is not None, sql
            assert compiled[:2] == (sql, params)
            assert tuple(map(type, compiled[1])) == tuple(map(type, params))
            assert rows.query is query and vars(query) == snapshot
            assert rows._result_cache is None
        return {"ok": True}

    check(api)


def test_resolved_annotation_rows(on_loop):
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)
    scored = authors.annotate(score=F("pk") + 1)
    projected = scored.values("id", "score")
    pairs = scored.values_list("name", "score", named=True)
    ada = authors.get(name="Ada")
    # The model has Meta.ordering, and a single-row read drops it.
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).annotate(score=F("pk") * 2)
    post = posts.get(title="Lanes")
    for rows in (scored, projected, pairs, posts):
        assert rows.query.annotations
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows in (scored, projected, pairs, posts):
            assert compile_get(rows) is not None
        obj = await scored.aget(name="Ada")
        assert obj == ada and obj.score == ada.pk + 1 and obj._state.db == pg.ALIAS
        assert await projected.aget(pk=ada.pk) == {"id": ada.pk, "score": ada.pk + 1}
        assert await projected.aget(score=ada.pk + 1) == {"id": ada.pk, "score": ada.pk + 1}
        row = await pairs.aget(pk=ada.pk)
        assert (row.name, row.score) == ("Ada", ada.pk + 1)
        assert (await posts.aget(title="Lanes")).score == post.score
        assert await projected.afirst() == {"id": ada.pk, "score": ada.pk + 1}
        assert await projected.acount() == 3
        assert await projected.aexists()
        with pytest.raises(Author.DoesNotExist):
            await projected.aget(pk=0)
        with pytest.raises(Author.MultipleObjectsReturned):
            await projected.aget()
        return {"ok": True}

    check(api)


def test_resolved_annotation_reuses_a_column_after_a_correlated_aggregate(on_loop):
    # Django leaves its query flags on the column that every query shares.
    authors = Author.objects.using(pg.ALIAS)
    same = authors.filter(pk=OuterRef("pk"))
    matching = authors.filter(Exists(same)).annotate(key=F("pk"))
    assert matching.aggregate(total=Count("key")) == {"total": 3}
    rows = authors.annotate(score=F("pk") + 1).values("name", "score")
    expected = rows.get(name="Ada")
    assert "contains_subquery" in vars(rows.query.annotations["score"].lhs)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_get(rows) is not None
        assert await rows.aget(name="Ada") == expected
        return {"ok": True}

    check(api)


def compile_get(rows):
    return _orm_native.compile_select(rows, connections[pg.ALIAS], "get", (), {"pk": 1})


def test_resolved_annotations_read_live_operands_and_hooks(on_loop, monkeypatch):
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)
    rows = authors.annotate(score=F("pk") + 1).values("id", "score")
    ada = authors.get(name="Ada").pk
    objects = authors.annotate(score=F("pk") + 1)
    expression = rows.query.annotations["score"]
    api = BoltAPI()

    class Doubled(CombinedExpression):
        def as_sql(self, compiler, connection):
            return "2 * id", ()

    def negative(_self, _compiler, _connection):
        return "-17", ()

    @api.get("/read")
    async def read():
        async def score():
            return (await rows.aget(pk=ada))["score"]

        assert compile_get(rows) is not None
        assert await score() == ada + 1
        with monkeypatch.context() as patch:
            patch.setattr(expression.rhs, "value", 40)
            assert compile_get(rows)[1][0] == 40
            assert await score() == ada + 40
        with monkeypatch.context() as patch:
            patch.setitem(vars(expression), "as_sql", lambda _compiler, _connection: ("-17", ()))
            assert compile_get(rows) is None
            assert await score() == -17
        with monkeypatch.context() as patch:
            # An earlier Django read can leave the integer converter on the expression.
            patch.delitem(vars(expression), "convert_value", raising=False)
            patch.setitem(vars(expression), "output_field", models.FloatField())
            assert compile_get(rows) is None
            assert type(await score()) is float
        with monkeypatch.context() as patch:
            patch.setitem(vars(expression), "convert_value", lambda value, _expression, _connection: -value)
            assert compile_get(rows) is None
            assert await score() == -(ada + 1)
        with monkeypatch.context() as patch:
            patch.setattr(CombinedExpression, "as_sql", negative)
            assert compile_get(rows) is None
            assert await score() == -17
        with monkeypatch.context() as patch:
            patch.setattr(Col, "as_sql", lambda _self, _compiler, _connection: ("7", ()))
            assert compile_get(rows) is None and compile_get(objects) is None
        with monkeypatch.context() as patch:
            patch.setitem(rows.query.annotations, "score", Doubled(expression.lhs, "+", expression.rhs))
            assert compile_get(rows) is None
            assert await score() == 2 * ada
        with monkeypatch.context() as patch:
            # Django reads the mask of the query, not the fields of the QuerySet.
            patch.setattr(rows.query, "annotation_select_mask", set())
            assert compile_get(rows) is None
        assert await score() == ada + 1
        return {"ok": True}

    check(api)


def test_other_resolved_annotations_stay_on_django(on_loop):
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    prepared = [
        authors.annotate(marker=Value(3)),
        authors.annotate(key=F("pk")).values("key"),
        authors.alias(score=F("pk") + 1),
        authors.annotate(score=F("pk") + 1).filter(score__gt=1),
        authors.annotate(score=F("pk") + 1).order_by("score"),
        authors.annotate(score=F("pk") + 1).values("score").distinct(),
        authors.annotate(posts_count=Count("posts")),
        authors.annotate(score=models.ExpressionWrapper(F("pk") + 1, output_field=models.FloatField())),
        posts.annotate(score=F("author__pk") + F("author_id")),
        posts.annotate(score=F("author__id") + 1).filter(author__name="Ada"),
        posts.select_related("author").annotate(score=F("pk") + 1),
    ]
    for rows in prepared:
        assert rows.query.annotations
    expected = [[getattr(obj, "pk", obj) for obj in rows.all()] for rows in prepared]
    counts = [rows.count() for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, result, count in zip(prepared, expected, counts, strict=True):
            assert compile_rows(rows) is None, str(rows.query)
            assert [getattr(obj, "pk", obj) async for obj in rows.all()] == result
            assert await rows.acount() == count
        return {"ok": True}

    check(api)
