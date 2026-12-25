"""Queries that Django resolved before the read compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet, FieldDoesNotExist, FieldError
from django.db import connections
from django.db.models import Avg, Count, F, FloatField, Max, Min, Q, Sum, Value
from django.db.models.functions import Reverse
from django.db.models.lookups import Exact
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode
from django.test.utils import register_lookup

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


def deferred():
    authors = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    return [
        authors.only("name"),
        authors.only("pk", "name").filter(name__gt="A"),
        authors.filter(pk__gt=0).defer("bio", "email").order_by("bio"),
        authors.defer("name")[1:3],
        authors.defer("id").reverse(),
        posts.only("author"),
        posts.filter(published=False).defer("author_id", "content"),
    ]


def test_deferred_columns(on_loop, loop_selects):
    def plain(row):
        values = {key: value for key, value in vars(row).items() if key != "_state"}
        return values, row.get_deferred_fields(), row._state.adding, row._state.db

    authors = Author.objects.using(pg.ALIAS)
    # Django combines these names, or validates them when it compiles the query.
    combined = [
        authors.only("name").only("email"),
        authors.defer("name").defer("email"),
        authors.only("name", "email").defer("email"),
        authors.only("name").values("email"),
        authors.only("name").distinct(),
        BlogPost.objects.using(pg.ALIAS).only("title", "author__name").select_related("author"),
    ]
    for rows in [*deferred(), *combined]:
        assert rows.query
    check_sql([rows for rows in deferred() if rows.query and not rows.query.is_sliced])
    check_sql([rows for rows in combined if not rows.query.distinct], ("count", "exists"))
    prepared = [*deferred(), *combined]
    expected = [list(rows.all()) for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # The first pass uses resolved queries, the second uses new queries.
        for shapes in (prepared, deferred()):
            for rows, want in zip(shapes, expected, strict=False):
                loop_selects.clear()
                found = [row async for row in rows]
                assert len(loop_selects) == 1
                if rows._fields is None:
                    found, want = sorted(map(plain, found), key=repr), sorted(map(plain, want), key=repr)
                assert found == want, str(rows.query)
        assert compile_rows(authors.only("name")) is not None
        ada = await authors.only("name").aget(name="Ada")
        assert ada.get_deferred_fields() == {"email", "bio", "created_at"}
        # refresh_from_db() reads one column with only().
        await ada.arefresh_from_db(fields=["email"])
        assert ada.get_deferred_fields() == {"bio", "created_at"}
        nested = authors.filter(pk__in=authors.only("name").filter(name="Ada"))
        assert [row.name async for row in nested] == ["Ada"]
        for bad in (("missing",), ("name__x",)):
            with pytest.raises((FieldDoesNotExist, FieldError)):
                assert [row async for row in authors.only(*bad)]
            with pytest.raises((FieldDoesNotExist, FieldError)):
                assert [row async for row in authors.defer(*bad)]
        with pytest.raises(FieldDoesNotExist):
            assert [row async for row in authors.defer("pk")]
        with pytest.raises(TypeError):
            authors.values("name").only("name")
        with pytest.raises(TypeError):
            authors.only(None)
        assert (await authors.only("name").defer(None).aget(name="Ada")).get_deferred_fields() == set()
        return {"ok": True}

    check(api)


def test_deferred_columns_with_custom_loading(on_loop, monkeypatch):
    authors = Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        lazy = authors.only("name")
        assert compile_rows(lazy) is not None
        original = Query.get_select_mask
        calls = []

        def observe(query):
            calls.append(query)
            return original(query)

        with monkeypatch.context() as patch:
            patch.setattr(Query, "get_select_mask", observe)
            assert compile_rows(lazy) is None
            assert len([row async for row in lazy.all()]) == 3
            assert calls
        return {"ok": True}

    check(api)


def test_aggregate_ignores_unused_annotations(on_loop, loop_selects):
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)

    def shapes():
        return [
            authors.annotate(score=F("pk") + 1),
            authors.annotate(score=F("pk") + 1).filter(score__gt=2),
            authors.alias(score=F("pk") + 1).filter(Q(score=2) | Q(name="Cy")).order_by("score"),
            BlogPost.objects.using(pg.ALIAS).annotate(writer=F("author__name")).filter(author__name="Ada"),
        ]

    # Django needs a subquery, or the name of the annotation.
    others = [
        authors.values("name").annotate(size=Count("posts")),
        authors.annotate(size=Count("posts")),
        authors.annotate(score=F("pk") + 1).order_by("pk")[:2],
        authors.annotate(top=F("pk")),
        authors.values("id").annotate(name=F("email")),
    ]

    def arguments(rows):
        if "name" in rows.query.annotations:
            return {"top": Max("name")}
        return {"top": Max("pk"), "size": Count("*")}

    prepared = [*shapes(), *others]
    expected, statements = [], []

    def record(execute, sql, params, many, context):
        statements.append((sql, params))
        return execute(sql, params, many, context)

    with connections[pg.ALIAS].execute_wrapper(record):
        for rows in prepared:
            expected.append(rows.all().aggregate(**arguments(rows)))
    connection = connections[pg.ALIAS]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for concrete, lazy, statement in zip(prepared, shapes(), statements, strict=False):
            for rows in (concrete, lazy):
                compiled = _orm_native.compile_select(rows, connection, "aggregate", (), arguments(concrete))
                assert compiled[:2] == statement
        for rows in others:
            assert _orm_native.compile_select(rows, connection, "aggregate", (), arguments(rows)) is None
        for rows, want in zip(prepared, expected, strict=True):
            assert await rows.aaggregate(**arguments(rows)) == want
        for rows, want in zip(shapes(), expected, strict=False):
            assert await rows.aaggregate(top=Max("pk"), size=Count("*")) == want
        assert len(loop_selects) == len(prepared) + len(shapes())
        return {"ok": True}

    check(api)


def public():
    authors = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    named = authors.filter(pk__gt=0).order_by("name")
    return [
        named.annotate(score=F("pk") + 1),
        named.annotate(score=F("pk") + 1).values("id", "name", "score"),
        named.values("name").annotate(size=Count("id")),
        named.none(),
        authors.none(),
        authors.distinct(),
        authors.values("name").distinct(),
        authors.order_by("-name"),
        authors.only("name"),
        # The model has Meta.ordering.
        posts.filter(published=False),
        posts.distinct(),
        posts.select_related("author"),
        posts.filter(author__name="Ada").select_related("author"),
        posts.filter(author_id__gt=0).select_related("author").order_by("title"),
    ]


def test_public_iteration_keeps_the_state_of_django(on_loop):
    def state(rows):
        query = rows.query
        aliases = [(name, type(join), vars(join).get("join_type")) for name, join in query.alias_map.items()]
        leaves = [set(vars(leaf)) for leaf in query.where.children if vars(leaf)]
        return (
            aliases,
            query.alias_refcount,
            query.table_map,
            query.used_aliases,
            "base_table" in vars(query),
            query.order_by,
            leaves,
            {name: type(value) for name, value in query.annotation_select.items()},
            query.group_by is None,
        )

    expected = []
    for rows in public():
        items = list(rows)
        expected.append((state(rows), items))
    # Django resolves these queries here, before the loop reads them.
    prepared = public()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (rows, (want, items)) in enumerate(zip(prepared, expected, strict=True)):
            assert _orm_native.compile_select(rows.all(), connections[pg.ALIAS], "all") is not None, i
            found = [row async for row in rows]
            assert sorted(map(repr, found)) == sorted(map(repr, items))
            assert state(rows) == want, i
        return {"ok": True}

    check(api)


def test_a_read_by_django_keeps_the_native_plan(on_loop, monkeypatch):
    authors = Author.objects.using(pg.ALIAS).filter(pk__gt=0)

    def shapes():
        return [
            authors.annotate(score=F("pk") + 1),
            authors.values("name").annotate(size=Count("id"), top=Max("pk"), low=Min("pk")),
            authors.values("name").annotate(total=Sum("pk"), mean=Avg("pk")).order_by("name"),
            authors.annotate(size=Count("posts")).filter(size__gt=0),
            authors.values("name").annotate(size=Count("*")),
        ]

    # A sync view, or the first request of a cold pool, reads the same QuerySet with Django.
    prepared = shapes()
    expected = [list(rows.all()) for rows in prepared]
    for rows in prepared:
        assert rows.query
        assert rows.count() and rows.exists() and list(rows.values_list())
    size = prepared[1].query.annotations["size"]
    assert "convert_value" in vars(size) and "output_field" not in vars(size)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (rows, want) in enumerate(zip(prepared, expected, strict=True)):
            for terminal in ("all", "get", "exists"):
                assert _orm_native.filtered_plan(rows, terminal) is not None, (i, terminal)
            found = [row async for row in rows]
            assert sorted(map(repr, found)) == sorted(map(repr, want))
        # A converter or an output field of the application stays with Django.
        for name, value in (("convert_value", lambda value, _expression, _connection: value), ("output_field", None)):
            with monkeypatch.context() as patch:
                patch.setitem(vars(size), name, value)
                assert _orm_native.filtered_plan(prepared[1].all(), "all") is None
        with monkeypatch.context() as patch:
            patch.setattr(Count, "output_field", FloatField())
            assert _orm_native.filtered_plan(prepared[1].all(), "all") is None
        assert _orm_native.filtered_plan(prepared[1].all(), "all") is not None
        return {"ok": True}

    check(api)


def test_plain_conditions_become_a_query_without_the_django_filter(on_loop):
    def shapes():
        authors = Author.objects.using(pg.ALIAS)
        return [
            authors.filter(name="Ada", email__contains="a", pk__gte=1),
            authors.filter(name__in=["Ada", "Bob"], bio__isnull=False).filter(pk__lte=9, name__gt="A").order_by("-pk"),
        ]

    expected = [rows.annotate(low=Reverse("name")) for rows in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(Author) as calls:
            found = [rows.annotate(low=Reverse("name")) for rows in shapes()]
        assert calls["Query.add_q"] == 0
        for rows, want in zip(found, expected, strict=True):
            assert type(rows._query) is Query
            assert rows.query.sql_with_params() == want.query.sql_with_params()
            assert rows.query.used_aliases == want.query.used_aliases
            assert rows.query.alias_refcount == want.query.alias_refcount
            assert [type(node) for node in rows.query.where.children] == [
                type(node) for node in want.query.where.children
            ]
            assert [row.low async for row in rows]
        return {"ok": True}

    check(api)


def test_group_is_native_after_a_field_loses_its_own_lookup(on_loop):
    class Same(Exact):
        lookup_name = "same"

    title = BlogPost._meta.get_field("title")
    posts = BlogPost.objects.using(pg.ALIAS).order_by().values("author_id").annotate(last=Max("title"))
    assert posts.query.annotations["last"].output_field is title
    with register_lookup(title, Same):
        assert compile_rows(posts) is None
    # Django keeps the empty registry on the field.
    assert vars(title)["instance_lookups"] == {}
    check_sql([posts], ("all",))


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
