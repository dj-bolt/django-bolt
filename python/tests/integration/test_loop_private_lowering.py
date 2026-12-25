"""Queries that Django resolved before the read compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import Avg, Count, F, Max, Q, Sum, Value
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode

from django_bolt import BoltAPI, _orm_native, _orm_scalar
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects
TERMINALS = ("all", "first", "last", "count", "exists")


def compile_rows(rows, terminal="all"):
    return _orm_native.compile_select(rows, connections[pg.ALIAS], terminal, private=True)


def django_sql(rows, terminal):
    """Return the statement that the synchronous method sends."""
    query = rows.query
    if terminal == "count":
        statements = []

        def record(execute, sql, params, many, context):
            statements.append((sql, params))
            return execute(sql, params, many, context)

        with connections[pg.ALIAS].execute_wrapper(record):
            rows.count()
        return statements[0] if statements else ("", ())
    if terminal == "exists":
        query = query.exists()
    elif terminal == "first":
        query = (rows if rows.ordered else rows.order_by("pk"))[:1].query
    elif terminal == "last":
        query = (rows.reverse() if rows.ordered else rows.order_by("-pk"))[:1].query
    try:
        return query.get_compiler(using=pg.ALIAS).as_sql()
    except EmptyResultSet:
        return "", ()


def check_sql(prepared, terminals=TERMINALS):
    cases = [(rows, terminal) for rows in prepared for terminal in terminals]
    expected = [django_sql(rows.all(), terminal) for rows, terminal in cases]
    fresh = [rows.all() for rows, _ in cases]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (_, terminal), (sql, params) in zip(fresh, cases, expected, strict=True):
            snapshot = vars(rows.query).copy()
            compiled = compile_rows(rows, terminal)
            assert compiled is not None, (terminal, sql)
            assert compiled[:2] == (sql, params)
            # DB-API adapters can wrap an int, but the class must be the class that Django sends.
            assert [type(p) for p in compiled[1]] == [type(p) for p in params]
            assert vars(rows.query) == snapshot
        return {"ok": True}

    check(api)


def conditions():
    authors = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    return [
        authors.filter(Q(name="Ada") | Q(name="Bob")),
        authors.filter(Q(name="Ada") | Q(name__gt="B", pk__lte=9) | ~Q(email="x")),
        authors.exclude(name="Ada"),
        authors.exclude(name="Ada", pk=1),
        authors.exclude(Q(name="Ada") | Q(pk__in=[1, 2])),
        authors.filter(Q(Q(name="Ada") | Q(name="Bob")) & Q(Q(pk=1) | ~Q(pk=2))),
        authors.exclude(Q(name="Ada") & ~Q(pk=2)),
        authors.filter(Q(pk__in=[]) | Q(name="Ada")),
        authors.filter(pk__in=[]),
        authors.filter(name__gt=F("email")),
        authors.filter(Q(name=F("email")) | Q(name="Ada")).order_by("-name"),
        posts.filter(Q(author__name="Ada") | Q(published=False)).order_by("title"),
        authors.filter(posts__published=False),
        authors.filter(posts__published=False, posts__title="Lanes"),
        authors.filter(Q(posts__published=False) | Q(name="Cy")),
        authors.filter(posts__published=False).distinct(),
        posts.filter(published=False).select_related("author"),
    ]


def annotations():
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    scored = authors.annotate(score=F("pk") + 1)
    return [
        authors.annotate(marker=Value(3)),
        authors.annotate(key=F("pk")).values("key"),
        authors.alias(score=F("pk") + 1),
        authors.alias(score=F("pk") + 1).order_by("score"),
        scored.filter(score__gt=1),
        scored.filter(score__gt=1, name__lt="Z").filter(score=2),
        scored.filter(Q(score=1) | Q(name="Ada")),
        scored.order_by("-score", "id"),
        posts.annotate(writer=F("author__name")).values("id", "writer"),
        posts.annotate(score=F("author__pk") + F("author_id")),
        posts.values("id", "author__name"),
        posts.values_list("author__name", flat=True).order_by("author__name"),
    ]


def groups():
    authors = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    local = posts.filter(pk__gt=0).order_by()
    by_author = local.values("author_id")
    return [
        by_author.annotate(size=Count("id"), highest=Max("title")),
        by_author.annotate(size=Count("id")).filter(size__gt=1),
        by_author.annotate(size=Count("id")).filter(size__gt=1, published=False),
        by_author.annotate(size=Count("id", filter=Q(published=True))),
        by_author.annotate(size=Count("id", filter=Q(published=True) | Q(title="Lanes"))),
        by_author.annotate(size=Count("id", filter=~Q(title="Lanes"))),
        by_author.annotate(total=Sum("id"), mean=Avg("id"), titles=Count("title", distinct=True)),
        by_author.annotate(total=Sum(F("id") + 1)),
        by_author.alias(size=Count("id")).filter(size__gt=1),
        local.values("author_id", "published").annotate(size=Count("id")).values("size"),
        local.values("author__name").annotate(size=Count("id")),
        local.annotate(score=F("pk") + 1).values("score").annotate(size=Count("*")),
        local.annotate(size=Count("id")).values("id", "size"),
        authors.annotate(size=Count("posts")),
        authors.annotate(size=Count("posts")).filter(size__gt=1, name="Ada"),
        authors.annotate(last=Max("posts__title")).values("name", "last"),
        authors.values("name").annotate(size=Count("posts")),
    ]


@pytest.mark.parametrize("shapes", [conditions, annotations])
@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_resolved_query_sql(on_loop, shapes):
    check_sql(shapes())


def test_resolved_group_sql(on_loop):
    # Django rejects first() and last() for a group with no ordering.
    check_sql(groups(), ("all", "count", "exists"))
    posts = BlogPost.objects.using(pg.ALIAS).values("published").annotate(size=Count("id"))
    check_sql([posts.order_by("-size", "published"), posts.order_by("published")])
    check_sql([posts.order_by("-size", "published")[:4]], ("all", "count", "exists"))


@pytest.mark.parametrize("shapes", [conditions, annotations, groups])
def test_resolved_query_rows(on_loop, shapes):
    def plain(row):
        if not hasattr(row, "_meta"):
            return type(row), row
        cached = {key: value.pk for key, value in row._state.fields_cache.items()}
        return type(row), {k: v for k, v in vars(row).items() if k != "_state"}, row._state.db, cached

    prepared = shapes()
    expected = [([plain(row) for row in rows.all()], rows.count(), rows.exists()) for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (items, size, exists) in zip(prepared, expected, strict=True):
            # Without an ordering, PostgreSQL can choose any order.
            found = [plain(row) async for row in rows.all()]
            assert sorted(map(repr, found)) == sorted(map(repr, items)), str(rows.query)
            assert await rows.acount() == size
            assert await rows.aexists() is exists
            # The public query keeps its own results.
            found = [plain(row) async for row in rows]
            assert sorted(map(repr, found)) == sorted(map(repr, items))
            assert rows._result_cache is not None
        return {"ok": True}

    check(api)


def test_public_iteration_leaves_the_caches_of_django(on_loop):
    def shapes():
        authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
        return [
            authors.annotate(score=F("pk") + 1),
            authors.annotate(score=F("pk") + 1).values("id", "name", "score"),
            authors.values("name").annotate(size=Count("id")),
        ]

    def state(rows):
        # Each version of Django fills this cached property at a different step.
        assert rows.query.annotation_select
        query = vars(rows.query)
        leaves = [set(vars(leaf)) for leaf in rows.query.where.children]
        return set(query), query["_annotation_select_cache"] and set(query["_annotation_select_cache"]), leaves

    expected = []
    for rows in shapes():
        list(rows)
        expected.append(state(rows))
    # Django resolves these queries here, before the loop reads them.
    prepared = shapes()
    for rows in prepared:
        assert rows.query.where
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, want in zip(prepared, expected, strict=True):
            assert _orm_native.compile_select(rows, connections[pg.ALIAS], "all") is not None
            assert [row async for row in rows] == rows._result_cache
            assert state(rows) == want
        return {"ok": True}

    check(api)


def test_empty_query_sends_no_statement(on_loop, loop_selects, monkeypatch):
    authors = Author.objects.using(pg.ALIAS)
    shapes = [authors.none(), authors.filter(name="Ada").none(), authors.values("id").none()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(Author) as calls:
            for rows in shapes:
                assert compile_rows(rows) == ("", (), None)
                assert [row async for row in rows.all()] == []
                assert await rows.acount() == 0
                assert await rows.aexists() is False
                assert await rows.afirst() is None
        assert calls["SQLCompiler.as_sql"] == 0 and loop_selects == []
        # An application can make this node match again.
        with monkeypatch.context() as patch:
            patch.setattr(NothingNode, "as_sql", lambda *_: ("1 = 1", []))
            assert compile_rows(shapes[0]) is None
            assert len([row async for row in shapes[0].all()]) == 3
        return {"ok": True}

    check(api)


def test_resolved_condition_reads_live_state_and_hooks(on_loop, monkeypatch):
    authors = Author.objects.using(pg.ALIAS)
    either = authors.filter(Q(name="Ada") | Q(name="Bob"))
    counted = authors.annotate(size=Count("posts")).filter(size__gt=1)
    group = either.query.where.children[0]
    api = BoltAPI()

    async def names(rows):
        return sorted([row.name async for row in rows.all()])

    @api.get("/read")
    async def read():
        assert await names(either) == ["Ada", "Bob"]
        with monkeypatch.context() as patch:
            patch.setattr(group.children[1], "rhs", "Cy")
            assert compile_rows(either)[1] == ("Ada", "Cy")
            assert await names(either) == ["Ada", "Cy"]
        with monkeypatch.context() as patch:
            patch.setattr(group, "negated", True)
            assert await names(either) == ["Cy"]
        with monkeypatch.context() as patch:
            patch.setattr(group, "as_sql", lambda *_: ("name = 'Cy'", []), raising=False)
            assert compile_rows(either) is None
            # Django copies the node without this attribute.
            assert await names(either) == ["Ada", "Bob"]
        with monkeypatch.context() as patch:
            original = WhereNode.as_sql
            patch.setattr(WhereNode, "as_sql", lambda *args: original(*args))
            assert compile_rows(either) is None
            assert await names(either) == ["Ada", "Bob"]
        assert compile_rows(counted) is not None
        assert await names(counted) == ["Ada"]
        with monkeypatch.context() as patch:
            patch.setattr(counted.query.annotations["size"], "function", "MIN")
            assert compile_rows(counted) is None
        with monkeypatch.context() as patch:
            patch.setattr(counted.query.annotations["size"], "distinct", True)
            sql = compile_rows(counted)
            assert sql is None or "COUNT(DISTINCT" in sql[0]
        assert compile_rows(either) is not None
        return {"ok": True}

    check(api)


def test_resolved_queries_that_stay_on_django(on_loop):
    authors = Author.objects.using(pg.ALIAS)
    prepared = [
        authors.filter(Q(name="Ada") ^ Q(email="x")),
        authors.filter(pk__lt=F("pk") + 1),
        BlogPost.objects.using(pg.ALIAS).filter(tags__name="a"),
        authors.annotate(size=Count("posts")).filter(posts__published=False),
    ]
    expected = [sorted(row.pk for row in rows.all()) for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, want in zip(prepared, expected, strict=True):
            assert compile_rows(rows) is None, str(rows.query)
            assert sorted([row.pk async for row in rows.all()]) == want
        return {"ok": True}

    check(api)


def test_scalar_queries_match_django(on_loop, monkeypatch):
    authors = Author.objects.using(pg.ALIAS)
    supported = [
        authors.all(),
        authors.filter(name="Ada").order_by("-name"),
        authors.annotate(score=F("pk") + 1).filter(score__gt=1),
        BlogPost.objects.using(pg.ALIAS).select_related("author"),
        authors.defer("bio"),
        authors.extra(select={"one": "1"}),
    ]
    subquery = [
        authors.distinct(),
        authors[:2],
        authors.union(authors),
        authors.annotate(size=Count("posts")),
    ]
    for rows in supported:
        query = _orm_scalar.count_query(rows.query)
        assert query.get_compiler(using=pg.ALIAS).as_sql() == django_sql(rows, "count")
    for rows in subquery:
        assert _orm_scalar.count_query(rows.query) is None
    for rows in [*supported, authors.distinct(), authors[1:2], authors.values("name").annotate(size=Count("posts"))]:
        query = _orm_scalar.exists_query(rows.query)
        assert query.get_compiler(using=pg.ALIAS).as_sql() == django_sql(rows, "exists")
    for rows in (authors.union(authors), authors.distinct()[:2]):
        assert _orm_scalar.exists_query(rows.query) is None
    monkeypatch.setattr(Query, "exists", lambda query: query)
    monkeypatch.setattr(Query, "get_count", lambda *_args: 41)
    assert _orm_scalar.exists_query(authors.query) is None
    assert _orm_scalar.count_query(authors.query) is None
