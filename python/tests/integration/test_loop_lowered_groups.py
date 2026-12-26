"""Grouped expressions compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

import django
import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connections
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    RowRange,
    StdDev,
    Subquery,
    Sum,
    Value,
    ValueRange,
    Variance,
    When,
    Window,
)
from django.db.models.functions import Coalesce, DenseRank, Lag, LastValue, Lead, Lower, Ntile, Rank, RowNumber
from django.db.models.lookups import GreaterThan, IContains

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_private_lowering import TERMINALS, check_sql, compile_rows, django_sql

if django.VERSION >= (6, 0):
    from django.db.models import StringAgg
else:
    from django.contrib.postgres.aggregates import StringAgg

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


def query_sql(rows):
    return rows.query.get_compiler(using=pg.ALIAS).as_sql()


def fresh_sql(build):
    """Compile queries that the handler builds. Then compare the Query that they replay to."""
    expected = [
        [django_sql(rows.all(), terminal) for terminal in supported(rows)] + [query_sql(rows)] for rows in build()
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
            assert query_sql(rows) == wanted[-1]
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


def inner_queries():
    """Groups, annotations, comparisons and set operations inside another query."""
    authors = Author.objects.using(pg.ALIAS)
    rows = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    local = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by()
    own = BlogPost.objects.using(pg.ALIAS).filter(author=OuterRef("pk")).order_by()
    counted = local.values("author").annotate(size=Count("id"))

    def per_author(total):
        return Subquery(own.values("author").annotate(total=total).values("total"))

    return [
        authors.annotate(size=per_author(Count("*"))),
        authors.annotate(size=Coalesce(per_author(Count("*")), 0)).filter(size__gt=1).order_by("-size"),
        authors.annotate(size=per_author(Count("id", filter=Q(published=True)))),
        authors.annotate(size=per_author(Sum("id", default=0))),
        authors.annotate(mean=per_author(Avg(flag(published=True)))),
        authors.annotate(last=Subquery(own.annotate(low=Lower("title")).order_by("-low").values("low")[:1])),
        authors.filter(pk__in=counted.filter(size__gt=1).values("author")),
        authors.filter(pk__in=counted.filter(Q(size__gt=1) | Q(author=1)).values("author")),
        authors.filter(pk__in=local.annotate(more=F("id") + 1).filter(more__gt=2).values("author")),
        # Each table of the inner query takes an alias, also in a comparison with a column.
        authors.filter(pk__in=local.filter(Q(id__gt=F("author_id")) | Q(published=True)).values("author")),
        authors.filter(Exists(own.values("author").annotate(size=Count("*")).filter(size__gt=1))),
        rows.filter(author__in=authors.annotate(size=Count("posts")).filter(size__gt=1)),
        *right_sides(rows, authors),
        *patterns(authors),
        authors.filter(pk__in=local.filter(id=1).values("author").union(local.filter(id=2).values("author"))),
        authors.exclude(
            pk__in=local.annotate(more=F("id") + 1).filter(more=2).values("author").difference(authors.values("id"))
        ),
        authors.filter(Q(pk__in=local.none()) | Q(pk=1)),
    ]


def right_sides(local, authors):
    posts = BlogPost.objects.using(pg.ALIAS)

    def newest():
        # Django renames the tables of a QuerySet in lists that its clones share. Use each one only once.
        return Subquery(posts.filter(author=OuterRef("author")).order_by("-id").values("id")[:1])

    return [
        local.filter(id__gt=newest()),
        local.filter(Q(id__lte=newest()) | Q(published=True)),
        local.exclude(id__gte=newest()),
        local.filter(id=newest()),
        local.filter(id__lt=posts.filter(published=True).order_by("id").values("id")[:1]),
        authors.filter(pk__in=Subquery(posts.filter(pk__gt=0).order_by().values("author"))),
    ]


def patterns(authors):
    """Text tests against a column of the outer query."""
    posts = BlogPost.objects.using(pg.ALIAS)
    lookups = ("contains", "icontains", "startswith", "istartswith", "endswith", "iendswith", "iexact")
    return [authors.filter(Exists(posts.filter(**{f"title__{name}": OuterRef("name")}))) for name in lookups]


def test_builds_fresh_inner_queries(on_loop):
    fresh_sql(inner_queries)


def test_lowers_the_right_side_of_a_comparison(on_loop):
    authors = Author.objects.using(pg.ALIAS)
    local = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    nothing = BlogPost.objects.using(pg.ALIAS).none()
    rows = [*right_sides(local, authors), *patterns(authors), authors.exclude(pk__in=nothing)]
    for item in rows:
        check_sql([item])


def test_keeps_the_state_of_an_ordered_inner_query(on_loop):
    def states(compile_query):
        rows = BlogPost.objects.using(pg.ALIAS).order_by()
        for key in ("id", "-id", "title"):
            outer = rows.filter(id__lt=BlogPost.objects.order_by(key).values("id")[:1])
            assert outer.query
            assert compile_query(outer) is not None
            yield vars(outer.query.where.children[-1].rhs).keys()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        connection = connections[pg.ALIAS]
        native = states(lambda rows: _orm_native.compile_select(rows, connection, "all"))
        # Django finds the base table only if ORDER BY has no position.
        assert list(native) == list(states(query_sql))
        return {"ok": True}

    check(api)


def test_reads_inner_queries_like_django(on_loop, loop_selects):
    posts()
    Author.objects.using(pg.ALIAS).create(name="n%", email="n@example.com")
    BlogPost.objects.using(pg.ALIAS).create(
        title="xN%x", content="", author=Author.objects.using(pg.ALIAS).get(name="Ada")
    )
    expected = [list(item.values()) for item in inner_queries()]
    assert any(expected) and not all(expected)
    loop_selects.clear()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for item, wanted in zip(inner_queries(), expected, strict=True):
            got = [row async for row in item.values()]
            key = lambda row: row["id"]  # noqa: E731
            assert sorted(got, key=key) == sorted(wanted, key=key), query_sql(item)
            assert [[type(value) for value in row.values()] for row in got] == [
                [type(value) for value in row.values()] for row in wanted
            ]
        return {"ok": True}

    check(api)
    assert len(loop_selects) == len(expected)


def test_checks_the_hooks_of_an_inner_query(on_loop, monkeypatch):
    """The loop reads an inner query only if Django's own code would make the same SQL."""
    authors = Author.objects.using(pg.ALIAS)

    class Tail(Subquery):
        template = "(%(subquery)s OFFSET 0)"

    def build():
        own = BlogPost.objects.using(pg.ALIAS).filter(author=OuterRef("pk")).order_by()
        by_author = own.values("author").annotate(size=Count("*"))
        return [
            authors.annotate(size=Tail(by_author.values("size"))),
            authors.annotate(size=Subquery(by_author.values("size"), template="(%(subquery)s OFFSET 0)")),
            authors.annotate(size=Coalesce(Tail(by_author.values("size")), 0)),
            # Lower() of an outer column is not a plain column.
            authors.filter(Exists(own.filter(title__icontains=Lower(OuterRef("name"))))),
        ]

    wanted = [query_sql(rows) for rows in build()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, want in zip(build(), wanted, strict=True):
            assert type(rows._query) is not _orm_native._Pending
            assert query_sql(rows) == want
        posts = BlogPost.objects.using(pg.ALIAS)
        own = posts.filter(author=OuterRef("pk")).order_by()
        counted = authors.annotate(size=Subquery(own.values("author").annotate(size=Count("*")).values("size")))
        text, prepared = [
            authors.filter(Exists(posts.filter(author=OuterRef("pk"), title__icontains=OuterRef("name"))))
            for _ in range(2)
        ]
        assert query_sql(prepared)
        assert None not in [compile_rows(rows) for rows in (counted, text, prepared)]
        with monkeypatch.context() as patch:
            patch.setattr(Count, "template", "%(function)s(%(expressions)s + 0)")
            assert compile_rows(counted) is None
            assert compile_rows(text) is not None
        with monkeypatch.context() as patch:
            patch.setitem(connections[pg.ALIAS].pattern_ops, "icontains", "LIKE {}")
            assert compile_rows(counted) is not None
            assert compile_rows(text) is None and compile_rows(prepared) is None
        with monkeypatch.context() as patch:
            patch.setattr(IContains, "process_rhs", IContains.process_rhs.__get__(None, IContains), raising=False)
            assert compile_rows(prepared) is None
        assert None not in [compile_rows(rows) for rows in (counted, text, prepared)]
        return {"ok": True}

    check(api)


def test_an_inner_query_keeps_its_own_values(on_loop, loop_selects):
    """A later change of the caller's list or QuerySet does not reach the query."""
    posts()
    api = BoltAPI()
    ids = [1, 2]
    seen = {}

    @api.get("/read")
    async def read():
        inner = BlogPost.objects.using(pg.ALIAS).order_by().annotate(more=F("id") + 1).filter(author_id__in=ids)
        rows = Author.objects.using(pg.ALIAS).filter(pk__in=inner.values("author"))
        ids.append(3)
        seen["params"] = compile_rows(rows)[1]
        first = compile_rows(rows)
        inner.query.set_empty()
        assert compile_rows(rows)[:2] == first[:2]
        # An explicit output field keeps the type of the count.
        total = BlogPost.objects.using(pg.ALIAS).filter(author=OuterRef("pk")).order_by().values("author")
        wide = Author.objects.using(pg.ALIAS).annotate(
            size=Subquery(total.annotate(size=Count("id")).values("size"), output_field=IntegerField())
        )
        assert all(type(row.size) in (int, type(None)) for row in [row async for row in wide])
        return {"ok": True}

    check(api)
    assert len(seen["params"]) == 2


def test_inner_queries_keep_the_errors_of_django(on_loop):
    rows, authors = BlogPost.objects.using(pg.ALIAS), Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for wrong in (rows.none(), rows.filter(pk=1), rows.filter(pk=1).union(rows.filter(pk=2))):
            with pytest.raises(ValueError, match='Use a QuerySet for "Author"'):
                rows.filter(author__in=wrong)
        for wrong in (authors.values("id", "name").none(), authors.values("id", "name").annotate(n=Count("id"))):
            with pytest.raises(ValueError, match="1 selected field"):
                rows.filter(author__in=wrong)
        return {"ok": True}

    check(api)


def text(delimiter):
    """Django 5.2 accepts only text as a delimiter."""
    return Value(delimiter) if django.VERSION >= (6, 0) else delimiter


def lists():
    """The statistics, and the aggregates that build a list."""
    authors = Author.objects.using(pg.ALIAS)
    by_author = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by().values("author_id")
    own = BlogPost.objects.using(pg.ALIAS).filter(author=OuterRef("pk")).order_by()
    return [
        by_author.annotate(spread=StdDev("id"), sample=Variance("id", sample=True)),
        by_author.annotate(spread=StdDev("id", True, filter=Q(published=True), default=0)).filter(spread__gte=0),
        by_author.annotate(spread=Variance("id") + 1).order_by("-spread"),
        by_author.annotate(titles=StringAgg("title", text(", "))),
        by_author.annotate(titles=StringAgg("title", text("%"), distinct=True, order_by="-title")),
        by_author.annotate(titles=StringAgg(Lower("title"), text("-"), order_by=[F("published").asc(), "-id"])),
        by_author.annotate(titles=StringAgg("title", text(","), filter=Q(published=True), default="-", order_by="id")),
        by_author.annotate(titles=StringAgg("title", text(","), order_by=F("id") * 2)).filter(titles__contains="o"),
        by_author.annotate(ids=ArrayAgg("id", order_by="id")).order_by("ids"),
        by_author.annotate(ids=ArrayAgg("title", distinct=True, filter=Q(published=True))),
        authors.annotate(titles=StringAgg("posts__title", text(","), order_by="posts__id"), size=Count("posts")),
        authors.annotate(titles=Lower(StringAgg("posts__title", text(","), order_by="posts__id"))),
        authors.annotate(spread=Subquery(own.values("author").annotate(spread=StdDev("id")).values("spread"))),
    ]


def same_rows(got, wanted):
    """Compare the values and their types. The order of the rows can be open."""
    return sorted(map(repr, got)) == sorted(map(repr, wanted))


def test_compiles_statistics_and_lists(on_loop):
    # Django compiles the subquery annotation of the last query itself.
    for rows in lists()[:-1]:
        check_sql([rows], supported(rows))
    fresh_sql(lists)


def test_reads_statistics_and_lists_like_django(on_loop, loop_selects):
    rows = posts().order_by()

    def arguments():
        return [
            {"x": StdDev("id"), "y": Variance("id", sample=True, default=1)},
            {"x": StringAgg("title", text(","), filter=Q(published=True), order_by=["author", "-id"])},
            {"x": StringAgg("title", text(","), order_by="id", default="-"), "y": Count("*")},
            {"x": ArrayAgg("title", order_by="-id"), "y": ArrayAgg("id", distinct=True)},
        ]

    empty = rows.filter(pk__in=[])
    ordered = rows.order_by("id")
    selected = [list(item.values()) for item in lists()]
    expected = [[source.aggregate(**item) for source in (rows, ordered[:2], empty)] for item in arguments()]
    prepared = lists()[:-1]
    for item in prepared:
        assert item.query
    connection = connections[pg.ALIAS]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for item, wanted in zip(lists(), selected, strict=True):
            assert same_rows([row async for row in item.values()], wanted)
        for item, wanted in zip(prepared, selected, strict=False):
            assert same_rows([row async for row in item.values()], wanted)
            # The second read uses the Query that Django compiled.
            assert query_sql(item)
            assert same_rows([row async for row in item.values()], wanted)
        for index, wanted in enumerate(expected):
            for source, want in zip((rows, ordered[:2], empty), wanted, strict=True):
                given = arguments()[index]
                assert _orm_native.compile_select(source.all(), connection, "aggregate", (), given) is not None
                assert repr(await source.aaggregate(**arguments()[index])) == repr(want)
        return {"ok": True}

    check(api)


def test_checks_the_hooks_of_a_list(on_loop, monkeypatch):
    class Joined(StringAgg):
        pass

    class Letter(str):
        pass

    def build():
        rows = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id")
        changed = StringAgg("title", text(","))
        changed.function = "ARRAY_AGG"
        spread = StdDev("id")
        spread.function = "SUM"
        return [
            rows.annotate(x=Joined("title", text(","))),
            rows.annotate(x=changed),
            rows.annotate(x=spread),
            rows.annotate(x=StringAgg("title", text(","), order_by=F("id").desc(nulls_last=True))),
            rows.annotate(x=StringAgg("title", text(","), order_by=F(Letter("id")))),
            rows.annotate(x=ArrayAgg("id", default=[])),
            rows.annotate(x=ArrayAgg("created_at")),
        ]

    wanted = [query_sql(rows) for rows in build()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for index, (rows, want) in enumerate(zip(build(), wanted, strict=True)):
            assert type(rows._query) is not _orm_native._Pending, index
            assert query_sql(rows) == want
        rows = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id")
        titles = rows.annotate(x=StringAgg("title", text(","), order_by="-id"))
        ids = rows.annotate(x=ArrayAgg("id"))
        spread = rows.annotate(x=StdDev("id"))
        assert None not in [compile_rows(item) for item in (titles, ids, spread)]
        for owner, item in ((StringAgg, titles), (ArrayAgg, ids)):
            with monkeypatch.context() as patch:
                patch.setattr(owner, "function", "MY_AGG")
                assert compile_rows(item) is None
            assert compile_rows(item) is not None
        with monkeypatch.context() as patch:
            patch.setattr(StdDev, "as_postgresql", StdDev.as_sql, raising=False)
            assert compile_rows(spread) is None
        assert compile_rows(spread) is not None
        return {"ok": True}

    check(api)


def number(**options):
    return Window(RowNumber(), **options)


def windows():
    rows = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    authors = Author.objects.using(pg.ALIAS)
    counted = rows.order_by().values("author_id").annotate(size=Count("id"))
    return [
        rows.annotate(place=number()),
        rows.annotate(place=number(partition_by="author", order_by=["-published", "id"])),
        rows.annotate(place=number(partition_by=[F("author"), F("id") + 1], order_by=Lower("title").desc())),
        rows.annotate(place=number(order_by="author__name")).order_by("-place"),
        rows.alias(place=number(order_by="-id")).order_by("place"),
        rows.annotate(place=number(order_by=flag(published=True))).order_by("place", "id"),
        rows.annotate(a=Window(Rank(), order_by="author"), b=Window(DenseRank(), order_by="author")),
        rows.annotate(part=Window(Ntile(2), order_by="id")),
        rows.annotate(last=Window(Lag("title"), order_by="id"), then=Window(Lead("id", 2, 0), order_by="id")),
        rows.annotate(x=Window(LastValue("title"), partition_by="author", order_by="id", frame=ValueRange())),
        rows.annotate(total=Window(Sum("id"), order_by="id", frame=RowRange(start=-1, end=0))),
        rows.annotate(total=Window(Sum("id"), order_by="id", frame=RowRange(start=1, end=2))),
        rows.annotate(mean=Window(Avg("id", filter=Q(published=True)), partition_by="author")),
        rows.annotate(spread=Window(StdDev("id"), partition_by="author")).filter(published=True),
        rows.values("title").annotate(place=number(order_by="id")).values("place"),
        # A window does not change the group of its query.
        counted.annotate(place=Window(Rank(), order_by=F("size").desc())),
        counted.annotate(place=Window(Rank(), order_by=["-size", "title"]), total=Window(Lag("size"), order_by="size")),
        authors.annotate(size=Count("posts")).annotate(place=Window(Rank(), order_by="-size")).filter(size__gte=1),
    ]


def test_compiles_windows(on_loop):
    for rows in windows():
        check_sql([rows], supported(rows) if rows.query.group_by is not None else TERMINALS)
    fresh_sql(windows)
    # Django keeps a window in the subquery of count() only if it names a column.
    for rows in windows():
        check_sql([rows.order_by("pk")[1:3]] if rows._fields is None else [], ("all", "count"))


def test_reads_windows_like_django(on_loop, loop_selects):
    posts()
    expected = [list(rows.values()) for rows in windows()]
    counts = [rows.count() for rows in windows()]
    prepared = windows()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for build, wanted, count in zip(windows(), expected, counts, strict=True):
            assert await build.acount() == count
            assert same_rows([row async for row in build.values()], wanted)
        for rows, wanted in zip(prepared, expected, strict=True):
            assert same_rows([row async for row in rows.values()], wanted)
            # The second read uses the Query that Django compiled.
            assert query_sql(rows)
            assert same_rows([row async for row in rows.values()], wanted)
        # A model row has the value as an attribute.
        ranked = BlogPost.objects.using(pg.ALIAS).annotate(place=number(order_by="-id")).order_by("place")
        assert [row.place async for row in ranked] == [*range(1, len(expected[0]) + 1)]
        return {"ok": True}

    check(api)


def test_checks_the_hooks_of_a_window(on_loop, monkeypatch):
    class Position(RowNumber):
        pass

    def build():
        rows = BlogPost.objects.using(pg.ALIAS).order_by()
        changed = RowNumber()
        changed.function = "RANK"
        placed = rows.annotate(place=number(order_by="id"))
        return [
            rows.annotate(place=Window(Position())),
            rows.annotate(place=Window(changed)),
            rows.annotate(place=number(order_by=F("id").desc(nulls_last=True))),
            rows.annotate(total=Window(Sum("id", default=0))),
            rows.annotate(total=Window(Sum("id"), output_field=IntegerField())),
            rows.annotate(more=number() + 1),
            # Django reads a filter on a window from another subquery.
            placed.filter(place=1),
            placed.annotate(more=F("place") + 1),
            # Django groups by the window, and PostgreSQL refuses it.
            placed.values("place").annotate(size=Count("id")),
        ]

    wanted = [query_sql(rows) for rows in build()]
    for rows in build():
        assert compile_rows(rows) is None
    api = BoltAPI()

    @api.get("/read")
    async def read():
        connection = connections[pg.ALIAS]
        for index, (rows, want) in enumerate(zip(build(), wanted, strict=True)):
            assert type(rows._query) is not _orm_native._Pending, index
            assert query_sql(rows) == want
        rows = BlogPost.objects.using(pg.ALIAS).annotate(
            place=number(order_by="id"), total=Window(Sum("id"), frame=RowRange(end=0))
        )
        assert compile_rows(rows) is not None
        for owner, name, value in (
            (RowNumber, "function", "RANK"),
            (Window, "template", "%(expression)s OVER(%(window)s)"),
            (Window, "as_postgresql", Window.as_sql),
            (RowRange, "frame_type", "RANGE"),
            (Sum, "function", "MAX"),
            (type(connection.ops), "CURRENT_ROW", "CURRENT  ROW"),
            (connection.ops, "UNBOUNDED_PRECEDING", "UNBOUNDED  PRECEDING"),
            (type(connection.features), "supports_over_clause", False),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, value, raising=False)
                assert compile_rows(rows) is None, name
            assert compile_rows(rows) is not None, name
        return {"ok": True}

    check(api)


def test_a_window_keeps_the_errors_of_django(on_loop):
    rows = BlogPost.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for frame, message in (
            (RowRange(start=2, end=1), "start cannot be greater than end"),
            (ValueRange(start=1), "start argument must be a negative integer"),
        ):
            with pytest.raises(ValueError, match=message):
                await rows.annotate(total=Window(Sum("id"), order_by="id", frame=frame)).afirst()
        return {"ok": True}

    check(api)
