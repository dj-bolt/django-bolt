"""aggregate() and count() of groups, slices and DISTINCT rows compile natively, with the SQL and the values of Django."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connections
from django.db.models import (
    Aggregate,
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
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Length, Lower
from django.db.models.lookups import GreaterThan
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import AggregateQuery
from django.test.utils import register_lookup

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


def sources():
    authors = Author.objects.using(pg.ALIAS)
    return authors, BlogPost.objects.using(pg.ALIAS)


def groups():
    """Return querysets that have the annotation ``n``."""
    authors, posts = sources()
    by_author = posts.values("author_id").annotate(n=Count("id"))
    return [
        by_author,
        by_author.order_by("-n", "author_id"),
        by_author.order_by("author_id")[:2],
        by_author.filter(n__gt=1),
        by_author.filter(n__gt=1, published=True).order_by("n")[1:],
        by_author.filter(n__gt=90),
        by_author.distinct(),
        by_author.values("n"),
        by_author.values("n").distinct(),
        posts.values("author__name").annotate(n=Count("id")),
        posts.annotate(score=F("id") + 1).values("score").annotate(n=Count("*")),
        posts.values("published").annotate(n=Count("id", filter=Q(title__gt="M") | Q(author_id=1))),
        posts.annotate(n=Count("id")),
        authors.annotate(n=Count("posts")),
        authors.annotate(n=Count("posts"), last=Max("posts__title")).filter(n__gt=0, name__lt="C").order_by("last"),
        authors.annotate(n=Count("posts")).order_by("-n", "name")[:2],
        authors.values("name").annotate(n=Count("posts")).order_by("name"),
        by_author.filter(pk__in=[]),
    ]


def slices():
    """Return querysets of sliced or DISTINCT rows. Each has the column ``pk``."""
    authors, posts = sources()
    scored = authors.annotate(score=F("pk") + 1)
    return [
        authors.order_by("name")[:2],
        authors.order_by("-name", "pk")[1:3],
        authors.filter(name__gt="A").reverse()[2:],
        authors.values("name")[:2],
        authors.distinct(),
        authors.values("name").distinct(),
        authors.values("name").distinct().order_by("email")[:2],
        authors.only("name")[:2],
        scored[:2],
        scored.order_by("-score")[:2],
        scored.filter(score__gt=1).values("score")[1:],
        authors.alias(score=F("pk") + 1).order_by("score")[:2],
        scored.values("score").distinct(),
        posts.filter(author__name="Ada")[:5],
        posts.order_by("author__name", "-title")[:2],
        posts.values("author__name").distinct(),
        posts.select_related("author").order_by("title")[:2],
        authors.filter(pk__in=[])[:2],
        authors.none(),
    ]


def group_columns():
    return [
        {"top": Max("n")},
        {"total": Sum("n"), "mean": Avg("n"), "low": Min("n"), "size": Count("*"), "keys": Count("n", distinct=True)},
        {"mixed": Sum(F("n") * 2 + F("id")), "highest": Max("id")},
        {"large": Count("id", filter=Q(n__gt=1)), "rest": Sum("n", filter=~Q(n=2) | Q(pk=1))},
        {"top": Max("n", default=7), "low": Min("n", default=0, filter=Q(n__gt=90))},
    ]


def slice_columns():
    return [
        {"size": Count("*")},
        {"top": Max("pk"), "low": Min("id"), "size": Count("pk"), "mean": Avg("pk"), "total": Sum("pk")},
        {"total": Sum(F("id") + 1), "names": Count("id", distinct=True)},
        {"large": Count("id", filter=Q(id__gt=1)), "top": Max("id", default=5)},
    ]


def conditions():
    """Return querysets without a subquery layout. Each has the annotation ``level``."""
    authors, _ = sources()
    level = Case(When(name__gt="B", then=Value(2)), default=Value(1))
    written = BlogPost.objects.filter(author=OuterRef("pk"))
    return [
        authors.filter(pk__gt=0).annotate(level=level),
        authors.filter(Exists(written)).annotate(level=level),
        authors.annotate(level=level).filter(level__gte=1, name__lt="C"),
        authors.annotate(level=Length("name")).exclude(name="Cy"),
    ]


def condition_columns():
    late = When(name__gt="B", then=Value(1))
    return [
        {"late": Sum(Case(late, default=Value(0))), "size": Count("*")},
        {"late": Count(Case(late)), "first": Min(Lower("name")), "widest": Max(Length("name"), default=0)},
        {"top": Max(Case(When(Q(name="Ada") | ~Q(pk=1), then=F("pk") * 2), default=Value(0))), "low": Min("level")},
        # Django puts parentheses around the condition of a CASE that a filter repeats.
        {"high": Count("pk", filter=Q(level__gt=1)), "total": Sum("level")},
    ]


def typed(result):
    return [(key, type(value), value) for key, value in result.items()]


def reference(rows, columns):
    """Return the statement and the result of the synchronous method."""
    statements = []

    def record(execute, sql, params, many, context):
        statements.append((sql, params))
        return execute(sql, params, many, context)

    with connections[pg.ALIAS].execute_wrapper(record):
        result = rows.count() if columns is None else typed(rows.aggregate(**columns))
    return statements[0] if statements else ("", ()), result


def compile_summary(rows, columns):
    terminal = "count" if columns is None else "aggregate"
    return _orm_native.compile_select(rows, connections[pg.ALIAS], terminal, (), columns)


def compare(shapes, columns):
    """Compare the resolved query and the pending plan of each shape with Django."""
    # Without an ordering, PostgreSQL can choose any rows for a slice. The SQL is the same.
    cases = [(i, j) for i in range(len(shapes())) for j in range(-1, len(columns()))]
    built = shapes()
    options = columns()
    expected = [reference(built[i].all(), options[j] if j >= 0 else None) for i, j in cases]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # A cold pool does not read the state of a resolved query.
        assert await Author.objects.using(pg.ALIAS).acount() == 3
        for (i, j), ((sql, params), result) in zip(cases, expected, strict=True):
            for rows in (built[i], shapes()[i]):
                snapshot = vars(rows._query).copy() if type(rows._query) is Query else None
                chosen = columns()[j] if j >= 0 else None
                with django_calls() as calls:
                    compiled = compile_summary(rows, chosen)
                    assert compiled is not None, (i, j, sql)
                    found = await rows.acount() if chosen is None else typed(await rows.aaggregate(**chosen))
                assert not calls, (i, j, calls)
                assert compiled[:2] == (sql, params), (i, j)
                assert [type(p) for p in compiled[1]] == [type(p) for p in params]
                assert found == result, (i, j, sql)
                assert snapshot is None or vars(rows._query) == snapshot
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_group_summaries(on_loop):
    compare(groups, group_columns)


def test_group_summaries_with_expressions(on_loop):
    def columns():
        return [
            {"both": Max("n") + Min("n")},
            {"top": Max("n"), "next": F("top") + 1},
            {"known": Coalesce(Max("n"), Value(0)), "low": Min("n")},
        ]

    # Django can find the result of the last group without a statement.
    compare(lambda: groups()[:-1], columns)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_slice_and_distinct_summaries(on_loop):
    compare(slices, slice_columns)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_conditional_summaries(on_loop):
    compare(conditions, condition_columns)


def test_reading_order_does_not_change_the_statement(on_loop):
    """Django caches values on the query and on the expressions when it compiles them."""
    built = [*groups(), *slices()]
    options = [Max("n")] * len(groups()) + [Max("pk")] * len(slices())
    expected = [reference(rows.all(), {"top": top}) for rows, top in zip(built, options, strict=True)]
    sizes = [len(rows.all()) for rows in built]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await Author.objects.using(pg.ALIAS).acount() == 3
        for rows, top, size, (statement, result) in zip(built, options, sizes, expected, strict=True):
            first = compile_summary(rows, {"top": top})
            assert first is not None and first[:2] == statement
            other = rows.all()
            assert len([row async for row in other]) == size
            again = compile_summary(rows, {"top": top})
            assert again is not None and again[:2] == statement
            if statement[0]:
                str(rows.query)
            # The compiler of Django resets the join counts of some queries. Then Django compiles the next read.
            for query in (rows, other):
                assert (again := compile_summary(query, {"top": top})) is None or again[:2] == statement
                assert typed(await query.aaggregate(top=top)) == result
        return {"ok": True}

    check(api)


def test_a_pending_group_replays_to_the_query_of_django(on_loop):
    # The last group has no SQL.
    expected = [str(rows.query) for rows in groups()[:-1]]
    results = [typed(rows.aggregate(top=Max("n"))) for rows in groups()[:-1]]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (sql, result) in enumerate(zip(expected, results, strict=True)):
            # Each source is new. A query that escapes stops the native plan of its relatives.
            rows = groups()[i]
            assert compile_summary(rows, {"top": Max("n")}) is not None
            assert str(rows.query) == sql
            assert typed(await rows.aaggregate(top=Max("n"))) == result
        return {"ok": True}

    check(api)


def test_defaults_of_an_empty_result_keep_their_class(on_loop):
    authors, _ = sources()

    def columns():
        return {
            "number": Max("n", default=3),
            "exact": Avg("n", default=2.5),
            "total": Sum("n", default=4),
            "size": Count("n"),
            "missing": Min("n"),
        }

    def shapes():
        rows = authors.annotate(n=Count("posts"))
        # One result needs no statement. PostgreSQL returns the default of the other one.
        return [rows.filter(pk__in=[]), rows.filter(name="nobody"), rows.filter(pk__in=[])[:2]]

    compare(shapes, lambda: [columns()])


class Doubled(Aggregate):
    function = "SUM"
    template = "2 * %(function)s(%(expressions)s)"


def refused():
    """Return pairs that Django must compile, each with a valid result."""
    authors, posts = sources()
    counted = posts.values("author_id").annotate(n=Count("id"))
    latest = Subquery(BlogPost.objects.filter(author=OuterRef("pk")).order_by("-title").values("title")[:1])
    changed = Max("n")
    changed.template = "MIN(%(expressions)s)"
    return [
        (counted, {"top": changed}),
        (counted, {"top": Doubled("n")}),
        (counted, {"top": Max("n", output_field=IntegerField())}),
        (counted, {"top": Max("n", filter=Q(n__lt=F("id")))}),
        (counted, {"top": Count("id", filter=Q(n__in=[F("id"), 1]))}),
        (counted, {"top": Max("n", default=Value(4))}),
        (counted, {"total": Sum("n", default=Decimal("4.0"))}),
        # Django reads the column of a subquery annotation from another subquery.
        (authors.annotate(latest=latest), {"top": Max("latest"), "size": Count("latest")}),
        (authors.annotate(latest=latest), {"size": Count("pk", filter=Q(latest__gt="M"))}),
        (counted, {"high": Sum(Case(When(n__gt=1, then=Value(1)), default=Value(0)))}),
        (posts.order_by("id")[:3], {"top": Count("id", filter=Q(author=1))}),
        (posts.order_by("id")[:3], {"top": Max("author__name", filter=Q(id__in=Author.objects.values("id")))}),
    ]


def test_other_expressions_use_django(on_loop):
    expected = [typed(rows.aggregate(**columns)) for rows, columns in refused()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await Author.objects.using(pg.ALIAS).acount() == 3
        for i, result in enumerate(expected):
            for build in (lambda rows: rows, lambda rows: rows.all()):
                rows, columns = refused()[i]
                rows = build(rows)
                assert compile_summary(rows, columns) is None, i
                assert typed(await rows.aaggregate(**columns)) == result, i
        return {"ok": True}

    check(api)


def test_errors_of_django_stay(on_loop):
    def shapes():
        authors, posts = sources()
        return [
            (posts.order_by("author_id").distinct("author_id"), {"top": Max("id")}),
            (authors.alias(n=Count("posts")), {"top": Max("n")}),
            (authors.values("id")[:2], {"top": Max("nothing")}),
            (authors.annotate(n=Count("posts")), {"top": "n"}),
        ]

    expected = []
    for rows, columns in shapes():
        with pytest.raises(Exception) as caught:  # noqa: PT011
            rows.aggregate(**columns)
        expected.append(caught.value)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (rows, columns), error in zip(shapes(), expected, strict=True):
            with pytest.raises(type(error)) as caught:
                await rows.aaggregate(**columns)
            assert str(caught.value) == str(error)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    ("owner", "name", "value"),
    [
        (Max, "function", "MIN"),
        (Aggregate, "as_sql", lambda *_args, **_kwargs: ("7", ())),
        (Query, "get_aggregation", lambda *_args: {"top": 7}),
        (Query, "set_annotation_mask", lambda *_args: None),
        (AggregateQuery, "get_compiler", None),
    ],
)
def test_changed_classes_use_django(on_loop, monkeypatch, owner, name, value):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors, posts = sources()
        await authors.acount()
        shapes = [
            (posts.values("author_id").annotate(n=Count("id")), "n"),
            (authors.order_by("id")[:2], "id"),
        ]
        built = [(rows.all(), key) for rows, key in shapes]
        assert all(compile_summary(rows, {"top": Max(key)}) is not None for rows, key in (*shapes, *built))
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, value or type("Other", (), {"__call__": getattr(owner, name)})())
            for rows, key in (*shapes, *built):
                assert compile_summary(rows, {"top": Max(key)}) is None
        assert all(compile_summary(rows, {"top": Max(key)}) is not None for rows, key in (*shapes, *built))
        return {"ok": True}

    check(api)


def test_a_changed_default_uses_django(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors, _ = sources()
        rows = authors.order_by("id")[:2]
        assert compile_summary(rows, {"top": Max("id", default=0)}) is not None
        with monkeypatch.context() as patch:
            patch.setattr(Coalesce, "function", "GREATEST")
            assert compile_summary(rows, {"top": Max("id", default=0)}) is None
            assert compile_summary(rows, {"top": Max("id")}) is not None
        return {"ok": True}

    check(api)


def test_a_registered_lookup_in_a_condition_uses_django(on_loop):
    class Reverse(GreaterThan):
        lookup_name = "gt"

        def as_sql(self, compiler, connection):
            sql, params = super().as_sql(compiler, connection)
            return sql.replace(">", "<"), params

    def shapes():
        authors, posts = sources()
        return [
            (posts.values("author_id").annotate(n=Count("id")), {"top": Count("id", filter=Q(id__gt=1))}),
            (authors.order_by("id")[:3], {"top": Count("id", filter=Q(id__gt=1))}),
        ]

    field = type(Author._meta.pk)
    with register_lookup(field, Reverse):
        expected = [rows.aggregate(**columns) for rows, columns in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        await Author.objects.using(pg.ALIAS).acount()
        assert all(compile_summary(rows, columns) is not None for rows, columns in shapes())
        with register_lookup(field, Reverse):
            assert all(compile_summary(rows, columns) is None for rows, columns in shapes())
            assert [await rows.aaggregate(**columns) for rows, columns in shapes()] == expected
        return {"ok": True}

    check(api)


def test_a_subquery_runs_one_statement_on_the_event_loop(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors, posts = sources()
        assert await posts.values("author_id").annotate(n=Count("id")).aaggregate(top=Max("n")) == {"top": 2}
        assert await authors.order_by("id")[:2].aaggregate(size=Count("*")) == {"size": 2}
        assert len(loop_selects) == 2
        assert all(b") subquery" in sql for _, sql in loop_selects)
        return {"ok": True}

    check(api)
