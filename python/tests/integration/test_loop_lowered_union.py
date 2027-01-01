"""union(), intersection() and difference() compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

import django
import pytest
from django.contrib.auth.models import Permission
from django.db import DatabaseError, NotSupportedError, connections
from django.db.models import Case, Count, Exists, F, OrderBy, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Lower
from django.db.models.query import EmptyQuerySet
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_private_lowering import TERMINALS, compile_rows, django_sql

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


def authors():
    return Author.objects.using(pg.ALIAS)


def posts():
    return BlogPost.objects.using(pg.ALIAS)


def left():
    return authors().filter(name__in=["Ada", "Bob"])


def right():
    return authors().filter(name__gt="B")


def simple():
    # A resolved operand changes how the next set operation starts. Do not share the operands.
    def empty():
        return authors().filter(pk__in=[])

    def names(rows):
        return rows.values("id", "name")

    return [
        left().union(right()),
        left().union(right(), all=True),
        left().union(right(), authors().exclude(name="Cy")),
        left().intersection(right()),
        left().difference(right()),
        authors().union(authors()),
        left().union(right()).order_by("-name", "pk", "id"),
        left().union(right()).reverse(),
        left().union(right()).order_by("name").reverse(),
        # Django 6.1 removes the ordering of an operand without a slice.
        left().order_by("name").union(right().order_by("-email")),
        left().order_by("name").union(right().order_by("-email")).order_by("id"),
        left().order_by("name")[:2].union(right().order_by("-email")[1:4]).order_by("id"),
        left().union(right().union(authors().filter(pk=1), all=True)),
        left().union(right()).order_by("name").union(authors().filter(pk=1)),
        left().union(right().intersection(authors())).difference(authors().filter(pk=1)),
        names(left()).union(names(right())),
        names(left()).union(names(right())).order_by("name", "-id"),
        names(left()).union(right()).order_by("name"),
        left().union(right()).values("name"),
        left().union(right()).values("name", "id").order_by("-id"),
        left().union(right()).values_list("name", flat=True).order_by("name"),
        # Django drops an empty operand of a union.
        left().union(empty()),
        empty().union(left()),
        empty().union(empty()),
        left().difference(empty()),
        empty().difference(left()),
        left().intersection(empty()),
        left().union(authors().none()),
        left().union(right()).none(),
    ]


def sliced():
    def empty():
        return authors().filter(pk__in=[])

    return [
        left().union(right())[:2],
        left().union(right()).order_by("name")[1:3],
        left().union(right()).order_by("name")[2:],
        left().union(right()).values("name").order_by("name")[:1],
        left().union(right())[1:1],
        # One more component keeps the two limits apart.
        left().union(empty())[:2],
        left()[:2].union(empty())[:1],
        left().union(authors().none())[:2],
        left().union(authors().filter(posts__published=True, pk__in=[]))[:2],
        left()[1:1].union(right()),
        left().union(right()[1:1])[:2],
    ]


def wide():
    def scored():
        return left().annotate(score=F("pk") + 1)

    def sizes():
        return posts().values("published").annotate(size=Count("id"))

    def published():
        return posts().filter(published=True)

    return [
        scored().union(right().annotate(score=F("pk") + 2)),
        scored().union(right().annotate(score=F("pk") + 2)).order_by("score", "name"),
        scored().values("score").union(right().annotate(score=F("pk") + 2).values("score")).order_by("-score"),
        left().annotate(kind=Value(1)).union(right().annotate(kind=Value(2))).order_by("kind", "id"),
        left().annotate(size=Count("posts")).union(right().annotate(size=Count("posts"))).order_by("-size", "id"),
        sizes().order_by("size").union(sizes().filter(size__gt=1).order_by("size")).order_by("-size", "published"),
        left().distinct().union(right()),
        left().values("name").distinct().union(right().values("name")),
        left().only("name", "email").union(right().only("name", "email")).order_by("name"),
        left().filter(posts__published=False).union(right()),
        published().select_related("author").union(posts().select_related("author")).order_by("title"),
        published().values("title", "author__name").union(posts().values("title", "author__name")).order_by("title"),
        # Each operand has its own model.
        left().values_list("name").union(posts().values_list("title")).order_by("name"),
    ]


def nested():
    """Each operand has a function, a condition or a subquery of its own."""

    def level(rows, title):
        return rows.annotate(level=Case(When(title__gt=title, then=Value("high")), default=Lower("title")))

    def written():
        return BlogPost.objects.filter(author=OuterRef("pk"))

    def first(rows):
        return rows.annotate(first=Subquery(written().order_by("title").values("title")[:1]))

    def ids(name):
        return posts().filter(author__in=authors().filter(name=name))

    return [
        level(posts(), "M").union(level(posts(), "P")).order_by("-level", "id"),
        level(posts(), "M").values("level").union(level(posts(), "P").values("level"), all=True).order_by("level"),
        left().filter(Exists(written())).union(right().filter(~Exists(written()))).order_by("name"),
        left().filter(Exists(written())).difference(right()),
        first(left()).union(first(right())).order_by("name"),
        first(left()).values("name", "first").union(first(right()).values("name", "first")).order_by("first", "name"),
        ids("Ada").union(ids("Bob")).order_by("title")[:2],
        ids("Ada").difference(ids("Bob")),
    ]


def hidden():
    """Each operand selects a column only to sort the result."""
    return [
        left().union(right()).values("name").order_by("email"),
        left().union(right()).values("name").order_by("email", "-id"),
        left().union(right()).values_list("name").order_by("email")[:2],
        left().union(right()).values_list("name", flat=True).order_by("-email"),
        posts().filter(published=True).union(posts()).values("title").order_by("author__name"),
    ]


def django_result(build, terminal):
    rows = build()
    if rows.query.is_sliced and terminal in ("first", "last"):
        return None
    try:
        return django_sql(rows, terminal)
    except (DatabaseError, TypeError) as exc:
        # Django refuses an ordering that the operands do not select.
        # Before Django 6.1, a sliced count of model rows has this error too.
        return exc


def check_shapes(shapes, terminals=TERMINALS):
    """Compare the statement of new querysets, and of querysets that Django resolved before the read."""
    size = len(shapes())
    # Django writes sort columns to the shared selection of a query. Build a new query each time.
    expected = [[django_result(lambda i=i: shapes()[i], terminal) for terminal in terminals] for i in range(size)]
    prepared = [shapes() for _ in terminals]
    for group in prepared:
        for rows in group:
            assert type(rows.query) is Query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = [shapes() for _ in terminals]
        for source in (fresh, prepared):
            for group, position in zip(source, range(len(terminals)), strict=True):
                for i, rows in enumerate(group):
                    if (want := expected[i][position]) is None:
                        continue
                    before = vars(rows.query).copy() if source is prepared else None
                    compiled = compile_rows(rows, terminals[position])
                    if compiled is None and isinstance(rows, EmptyQuerySet) and not rows.query.combinator:
                        # none() of one queryset is not a set operation.
                        continue
                    where = "prepared" if source is prepared else "fresh", i, terminals[position]
                    if isinstance(want, Exception):
                        assert compiled is None, where
                        continue
                    assert compiled is not None, where
                    assert compiled[:2] == want, where
                    assert [type(p) for p in compiled[1]] == [type(p) for p in want[1]], where
                    assert before is None or vars(rows.query) == before, where
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", [simple, sliced, wide, nested, hidden])
def test_combined_sql(on_loop, shapes):
    check_shapes(shapes)


def test_related_model_ordering(on_loop):
    # Permission.Meta.ordering follows a relation. Django joins it for each operand and for the result.
    rows = Permission.objects.using(pg.ALIAS)

    def shapes():
        named, first = rows.values("codename"), rows.filter(id=1)
        return [
            first.order_by("name"),
            rows.annotate(label=F("codename")),
            rows.distinct(),
            named.union(named),
            named.order_by("codename").union(named.order_by("codename")),
            first.values("id").union(left().values("id")),
        ]

    # The table does not exist, so only compile the statements.
    check_shapes(shapes, ("all", "first", "last", "exists"))

    def sizes():
        return rows.values("codename").annotate(size=Count("id"))

    check_shapes(lambda: [sizes(), sizes()[1:3], sizes().filter(size__gt=1)], ("all", "exists"))


def test_combined_sql_with_server_side_binding(on_loop):
    check_shapes(simple)


test_combined_sql_with_server_side_binding = pytest.mark.parametrize(
    "on_loop", [{"server_side_binding": True, "prepare_threshold": 1}], indirect=True
)(test_combined_sql_with_server_side_binding)


def plain(row):
    if not hasattr(row, "_meta"):
        return type(row).__name__, row
    cached = {key: value.pk for key, value in row._state.fields_cache.items()}
    return type(row), {k: v for k, v in vars(row).items() if k != "_state"}, row._state.db, cached


@pytest.mark.parametrize("shapes", [simple, sliced, wide, nested, hidden])
def test_combined_rows(on_loop, loop_selects, shapes):
    def ordered(rows, items):
        items = [repr(plain(row)) for row in items]
        # Without a total ordering, PostgreSQL can choose any order.
        return items if rows.query.order_by else sorted(items)

    def count(rows):
        try:
            return rows.count()
        except TypeError:
            # Before Django 6.1, count() cannot sort a slice of model rows by an unselected column.
            assert django.VERSION < (6, 1)
            return None

    expected = []
    for i in range(len(shapes())):
        rows = shapes()[i]
        expected.append((ordered(rows, list(rows)), count(shapes()[i]), shapes()[i].exists()))
    prepared = shapes()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for source in (shapes, lambda: prepared, shapes):
            for i, (items, size, exists) in enumerate(expected):
                rows = source()[i]
                if size is None:
                    with pytest.raises(TypeError):
                        await rows.acount()
                else:
                    assert await rows.acount() == size, i
                assert await rows.aexists() is exists, i
                found = [row async for row in rows]
                assert ordered(rows, found) == items, i
                # The first read, or Django's own compiler, resolved this query.
                again = source()[i]
                assert ordered(again, [row async for row in again.all()]) == items, i
        assert loop_selects
        return {"ok": True}

    check(api)


def test_single_rows(on_loop, loop_selects):
    def shapes():
        return [
            left().union(right()),
            left().union(right()).order_by("-name"),
            left().union(right()).values("name", "id").order_by("name"),
            left().intersection(right()),
            left().difference(authors()),
        ]

    expected = []
    for i in range(len(shapes())):
        first, last = shapes()[i].first(), shapes()[i].last()
        expected.append((first and plain(first), last and plain(last)))
    prepared = shapes()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for source in (prepared, shapes()):
            for rows, (first, last) in zip(source, expected, strict=True):
                row = await rows.afirst()
                assert (row and plain(row)) == first
                row = await rows.alast()
                assert (row and plain(row)) == last
            assert (await source[3].aget()).name == "Bob"
            with pytest.raises(Author.DoesNotExist):
                await source[4].aget()
            with pytest.raises(Author.MultipleObjectsReturned):
                await source[0].aget()
            with pytest.raises(NotSupportedError):
                await source[0].aget(name="Ada")
        assert len(loop_selects) == 26
        return {"ok": True}

    check(api)


def test_resolved_combinations_do_not_run_the_compiler_of_django(on_loop):
    prepared = [*simple(), *sliced()]
    size = len(simple())
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for i, rows in enumerate(prepared):
                assert i >= size or await rows.acount() >= 0
                assert await rows.aexists() in (True, False)
                assert "SQLCompiler.as_sql" not in calls, i
        return {"ok": True}

    check(api)


def test_replayed_combination_has_the_state_of_django(on_loop, monkeypatch):
    def state(query):
        return (
            query.combinator,
            query.combinator_all,
            query.order_by,
            query.default_ordering,
            query.standard_ordering,
            (query.low_mark, query.high_mark),
            query.selected,
            list(query.annotations),
            list(query.alias_map),
            query.alias_refcount,
            query.used_aliases,
            query.distinct,
            query.is_empty(),
            tuple(state(part) for part in query.combined_queries),
        )

    def shapes():
        joined = posts().filter(published=True).union(posts()).values("title", "author__name")
        return [*simple(), *sliced(), *wide(), joined, left().union(right()).all(), left().all().union(right().all())]

    def statement(rows):
        # The compiler can change the query, so compile it last.
        return django_sql(rows, "all")

    expected = [(state(rows.query), statement(rows)) for rows in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        native = 0
        for i, (rows, want) in enumerate(zip(shapes(), expected, strict=True)):
            native += _orm_native.pending(rows) is not None
            assert (state(rows.query), statement(rows)) == want, i
        # Only the shapes with none() start as a query of Django.
        assert native == len(expected) - 3
        return {"ok": True}

    check(api)


def test_public_iteration_keeps_the_state_of_django(on_loop):
    def state(query):
        annotations = {name: type(value) for name, value in query.annotation_select.items()}
        return (
            {name: vars(join).get("join_type") for name, join in query.alias_map.items()},
            query.alias_refcount,
            query.table_map,
            query.used_aliases,
            "base_table" in vars(query),
            query.order_by,
            query.selected,
            annotations,
            query.group_by is None
            and [set(vars(leaf)) for leaf in query.where.children if type(leaf) is not WhereNode],
            [state(part) for part in query.combined_queries],
        )

    def shapes():
        return [*simple(), *sliced(), *wide()]

    expected = []
    for rows in shapes():
        assert list(rows) is not None
        expected.append(state(rows.query))
    prepared = shapes()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        native = 0
        for i, (rows, want) in enumerate(zip(prepared, expected, strict=True)):
            # The other compiler of Bolt can leave fewer cached values than Django.
            if _orm_native.compile_select(rows, connections[pg.ALIAS], "all") is None:
                continue
            native += 1
            async for _ in rows:
                pass
            assert state(rows.query) == want, i
        assert native > len(prepared) * 2 // 3
        return {"ok": True}

    check(api)


def test_each_read_uses_the_live_operands(on_loop):
    rows = left().union(right()).order_by("name")
    operand = rows.query.combined_queries[1]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [row.name async for row in rows.all()] == ["Ada", "Bob", "Cy"]
        operand.add_q(Q(name="Bob"))
        assert [row.name async for row in rows.all()] == ["Ada", "Bob"]
        operand.set_limits(0, 0)
        assert [row.name async for row in rows.all()] == ["Ada", "Bob"]
        rows.query.combined_queries[0].where.children.clear()
        assert [row.name async for row in rows.all()] == ["Ada", "Bob", "Cy"]
        rows.query.combinator = "intersection"
        assert [row.name async for row in rows.all()] == []
        return {"ok": True}

    check(api)


class CustomQuery(Query):
    pass


class Name(str):
    __slots__ = ()


def test_overrides_use_django(on_loop, monkeypatch):
    def prepared():
        rows = left().union(right()).order_by("name")
        assert rows.query
        return rows

    custom = prepared()
    custom.query.combined_queries[1].__class__ = CustomQuery
    attribute = prepared()
    attribute.query.combined_queries[1].get_compiler = attribute.query.combined_queries[1].get_compiler
    operator = prepared()
    operator.query.combinator = Name("union")
    unknown = prepared()
    unknown.query.combinator = "minus"
    listed = prepared()
    listed.query.combined_queries = list(listed.query.combined_queries)
    unusual = prepared()
    vars(unusual.query)[Name("combinator")] = vars(unusual.query).pop("combinator")
    expression = left().union(right()).order_by(F("name").desc())
    assert type(expression.query.order_by[0]) is OrderBy
    rows = prepared()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_rows(rows) is not None
        for i, changed in enumerate((custom, attribute, operator, unknown, listed, unusual, expression)):
            assert compile_rows(changed) is None, i
        for changed in (custom, attribute, operator, listed, unusual):
            assert [row.name async for row in changed.all()] == ["Ada", "Bob", "Cy"]
        assert [row.name async for row in expression] == ["Cy", "Bob", "Ada"]

        calls = []
        for owner, name in (
            (SQLCompiler, "get_combinator_sql"),
            (Query, "set_values"),
            (Query, "add_annotation"),
        ):
            original = vars(owner)[name]

            def observe(self, *args, _original=original, _name=name, **kwargs):
                calls.append(_name)
                return _original(self, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(owner, name, observe)
                assert compile_rows(rows) is None, name
                assert [row.name async for row in rows.all()] == ["Ada", "Bob", "Cy"]
        assert "get_combinator_sql" in calls
        assert compile_rows(rows) is not None
        with monkeypatch.context() as patch:
            patch.setattr(connections[pg.ALIAS].features, "supports_select_intersection", False, raising=False)
            assert compile_rows(rows) is None
        return {"ok": True}

    check(api)


def test_errors_come_from_django(on_loop):
    def shapes():
        return [
            left().values("id").union(right()),
            left().values("id").union(right().values("id", "name")),
            left().union(right().values("id", "name")),
            left().values("id").union(right().values("id")).order_by("name"),
            left().union(right().values("id")).values("id").order_by("name"),
        ]

    def outcome(rows):
        try:
            return [plain(row) for row in rows]
        except Exception as exc:
            return type(exc), str(exc)

    expected = [outcome(rows) for rows in shapes()]
    assert sum(type(want) is tuple and issubclass(want[0], DatabaseError) for want in expected) >= 3
    prepared = shapes()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for source in (prepared, shapes()):
            for i, (rows, want) in enumerate(zip(source, expected, strict=True)):
                try:
                    found = [plain(row) async for row in rows]
                except Exception as exc:
                    found = type(exc), str(exc)
                    assert type(want) is tuple and found[0] is want[0], i
                    continue
                assert sorted(map(repr, found)) == sorted(map(repr, want)), i
        for method in ("filter", "exclude", "annotate", "distinct", "select_related", "only"):
            with pytest.raises(NotSupportedError):
                getattr(shapes()[3], method)("name")
        return {"ok": True}

    check(api)


def test_the_number_of_operands_has_a_limit(on_loop):
    def shapes():
        nested = left().union(right())
        for _ in range(9):
            nested = nested.union(right())
        wide = [left().union(*[right() for _ in range(9)]) for _ in range(8)]
        return [
            left().union(*[right() for _ in range(63)]),
            left().union(*[right() for _ in range(64)]),
            nested,
            wide[0].union(*wide[1:]),
        ]

    prepared = shapes()
    for rows in prepared:
        assert rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [compile_rows(rows) is not None for rows in prepared] == [True, False, False, False]
        for rows in (*prepared, *shapes()):
            assert sorted([row.name async for row in rows]) == ["Ada", "Bob", "Cy"]
        return {"ok": True}

    check(api)


def test_an_unselected_sort_column_of_model_rows(on_loop):
    # Django 6.1 can add the column. Earlier versions raise TypeError.
    def shapes():
        return [
            posts().filter(published=True).union(posts()).order_by("author__name", "title"),
            left().annotate(score=F("pk") + 1).union(right().annotate(score=F("pk") + 1))[:9],
        ]

    if django.VERSION < (6, 1):
        with pytest.raises(TypeError):
            list(shapes()[0])
        first = TypeError
    else:
        first = [plain(row) for row in shapes()[0]]
    second = sorted(repr(plain(row)) for row in shapes()[1])
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows, limited = shapes()
        if first is TypeError:
            assert compile_rows(rows) is None
            with pytest.raises(TypeError):
                assert [row async for row in rows]
        else:
            assert [plain(row) async for row in rows] == first
        assert sorted([repr(plain(row)) async for row in limited]) == second
        return {"ok": True}

    check(api)


def test_a_zero_slice_is_an_empty_operand(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        nothing, some = left()[1:1], right()
        assert nothing.union(some) is some
        assert nothing.union(nothing) is nothing
        assert nothing.intersection(some) is nothing
        assert some.intersection(nothing) is nothing
        assert nothing.difference(some) is nothing
        assert nothing.union(some, left()).query.combinator == "union"
        assert len(nothing.union(some, left()).query.combined_queries) == 2
        assert sorted([row.name async for row in some.union(nothing)]) == ["Bob", "Cy"]
        assert sorted([row.name async for row in some.difference(nothing)]) == ["Bob", "Cy"]
        return {"ok": True}

    check(api)
