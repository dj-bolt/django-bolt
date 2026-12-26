"""Grouped expressions compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

import pytest
from django.db import connections
from django.db.models import Avg, Case, Count, F, Max, Min, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Lower
from django.db.models.lookups import GreaterThan

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_private_lowering import TERMINALS, check_sql, compile_rows, django_sql

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


def flag(**condition):
    return Case(When(**condition, then=Value(1)), default=Value(0))


def expressions():
    """Annotations that combine, wrap or reuse an aggregate."""
    authors = Author.objects.using(pg.ALIAS)
    local = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by()
    by_author = local.values("author_id")
    counted = by_author.annotate(size=Count("id"))
    return [
        by_author.annotate(total=Sum("id", default=0)),
        by_author.annotate(total=Avg("id", default=1.5)).order_by("-total"),
        by_author.annotate(total=Coalesce(Sum("id"), 0)).filter(total__gt=1),
        by_author.annotate(total=Sum("id") + Max("id")).filter(total__gt=1).order_by("-total"),
        by_author.annotate(mean=Sum("id") / Count("id")),
        by_author.annotate(gap=Max("id") - Min("id", filter=Q(published=True))),
        by_author.annotate(total=Sum("id") + F("author_id")),
        by_author.annotate(total=Sum("id") + F("author__id")),
        by_author.annotate(total=Sum("id") + F("pk")),
        by_author.annotate(low=Lower(Max("title"))),
        counted.annotate(more=F("size") + 1),
        counted.annotate(more=F("size") + 1).filter(more__gt=1).order_by("more"),
        counted.annotate(many=flag(size__gt=1)),
        counted.annotate(many=flag(size__gt=1)).order_by("-many", "size"),
        counted.annotate(name=F("title")),
        by_author.alias(size=Count("id")).annotate(more=F("size") * 2),
        # Django gives the column of a relation filter another output field.
        counted.filter(Q(size=1) | Q(author_id=1)),
        authors.annotate(total=Sum("posts__id", default=0)),
        authors.annotate(total=Sum("posts__id") * F("pk")),
        authors.annotate(total=Sum("posts__id", filter=Q(posts__published=True), default=0)),
        authors.annotate(size=Count("posts")).annotate(more=F("size") + 1, low=Lower("name")).order_by("more", "pk"),
        # The primary key of a joined table replaces its other columns.
        authors.values("posts__id", "posts__title").annotate(size=Count("id")),
    ]


def supported(rows):
    """A values() query that groups has no order for first() and last()."""
    return TERMINALS if rows._fields is None else ("all", "count", "exists")


def test_lowers_expressions_over_aggregates(on_loop):
    for rows in expressions():
        check_sql([rows], supported(rows))


def fresh_sql(build):
    """Compile queries that the handler builds. Then compare the Query that they replay to."""
    expected = [
        [django_sql(rows.all(), terminal) for terminal in supported(rows)] + [str(rows.query)] for rows in build()
    ]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for index, wanted in enumerate(expected):
            rows = build()[index]
            assert type(rows._query) is _orm_native._Pending, wanted[0]
            for terminal, (sql, params) in zip(supported(rows), wanted, strict=False):
                compiled = compile_rows(rows, terminal)
                assert compiled is not None, (terminal, sql)
                assert compiled[:2] == (sql, params)
                assert [type(p) for p in compiled[1]] == [type(p) for p in params]
            assert str(rows.query) == wanted[-1]
        return {"ok": True}

    check(api)


def test_builds_fresh_expressions_over_aggregates(on_loop):
    def build():
        counted = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id").annotate(size=Count("id"))
        return [*expressions(), counted.filter(Q(size=1) | Q(author__id=1))]

    fresh_sql(build)


def posts():
    ada, bob = Author.objects.using(pg.ALIAS).filter(name__in=["Ada", "Bob"]).order_by("pk")
    BlogPost.objects.using(pg.ALIAS).bulk_create(
        BlogPost(title=title, content="", author=author, published=published)
        for title, author, published in [("One", ada, True), ("Two", ada, False), ("Three", bob, False)]
    )
    return BlogPost.objects.using(pg.ALIAS)


def test_returns_the_rows_of_django(on_loop, loop_selects):
    rows = posts()

    def build():
        by_author = rows.order_by().values("author__name")
        return [
            by_author.annotate(size=Count("id"))
            .annotate(more=F("size") + 1, many=flag(size__gt=1))
            .order_by("author__name"),
            by_author.annotate(mean=Avg("id", filter=Q(published=True), default=0) * 1.5).order_by(
                "mean", "author__name"
            ),
            by_author.annotate(text=Coalesce(Max("title", filter=Q(published=True)), Value("-"))).filter(text="-"),
        ]

    expected = [list(rows) for rows in build()]
    prepared = build()
    for item in prepared:
        assert item.query
    loop_selects.clear()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for wanted, resolved, fresh in zip(expected, prepared, build(), strict=True):
            got = [row async for row in resolved], [row async for row in fresh]
            assert got == (wanted, wanted)
            assert [[type(value) for value in row.values()] for row in got[1]] == [
                [type(value) for value in row.values()] for row in wanted
            ]
            # The second read uses the Query that Django compiled.
            assert str(resolved.query) and [row async for row in resolved.all()] == wanted
        return {"ok": True}

    check(api)
    assert len(loop_selects) == 9


def summaries():
    return [
        {"x": Sum("id") + Max("id")},
        {"x": Sum("id", default=0), "y": Avg("id", default=2.5)},
        {"x": Coalesce(Max("title"), Value("-")), "y": Count("*") * 2},
        {"x": Sum("id") / Count("id"), "y": F("x") + 1},
        {"x": Max("id") - Min("id")},
    ]


def test_aggregates_expressions(on_loop, loop_selects):
    rows = posts().order_by()
    sources = [rows.all(), rows.filter(published=True), rows.values("author_id").annotate(n=Count("id"))]
    empty = rows.filter(title="none")
    expected = [[source.aggregate(**arguments) for source in [*sources, empty]] for arguments in summaries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        connection = connections[pg.ALIAS]
        for index, wanted in enumerate(expected):
            for source, want in zip([*sources, empty], wanted, strict=True):
                arguments = summaries()[index]
                assert _orm_native.compile_select(source.all(), connection, "aggregate", (), arguments) is not None
                got = await source.aaggregate(**arguments)
                assert got == want
                assert [type(value) for value in got.values()] == [type(value) for value in want.values()]
        # Django sends a statement here, because an expression has no value for an empty result.
        none = rows.filter(pk__in=[])
        assert await none.aaggregate(x=Count("id"), y=Sum("id", default=0)) == {"x": 0, "y": 0}
        assert await none.aaggregate(x=Coalesce(Sum("id"), 3)) == {"x": 3}
        assert await rows.none().aaggregate(x=Count("id") + 1) == {"x": 1}
        return {"ok": True}

    check(api)


def test_declines_an_unsafe_expression(on_loop, monkeypatch):
    class Total(Sum):
        pass

    def build():
        rows = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id")
        changed = Coalesce(Sum("id"), 0)
        changed.template = "%(function)s(%(expressions)s, 1)"
        return [
            rows.annotate(total=Total("id") + 1),
            rows.annotate(total=changed),
            # A condition or a key that is not a column has no native group.
            rows.annotate(total=Sum("id") + F("id") * F("pk")),
            rows.annotate(size=Count("id")).annotate(more=Case(When(GreaterThan(F("size"), 1), then=Value(1)))),
        ]

    wanted = [str(rows.query) for rows in build()]
    normal = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id").annotate(total=Sum("id", default=0))
    before = str(normal.query)
    prepared = build()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, fresh, want in zip(prepared, build(), wanted, strict=True):
            assert compile_rows(rows) is None
            assert type(fresh._query) is not _orm_native._Pending
            assert str(fresh.query) == want
        assert compile_rows(normal) is not None
        with monkeypatch.context() as patch:
            patch.setattr(Coalesce, "function", "IFNULL")
            assert compile_rows(normal) is None
            patched = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id")
            assert "IFNULL" in str(patched.annotate(total=Sum("id", default=0)).query)
        assert compile_rows(normal) is not None
        assert str(normal.query) == before
        return {"ok": True}

    check(api)
