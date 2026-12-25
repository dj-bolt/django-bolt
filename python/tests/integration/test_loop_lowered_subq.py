"""Subqueries compile natively, with the SQL, the parameters and the rows of Django."""

from __future__ import annotations

import pytest
from django.db.models import BooleanField, CharField, Count, Exists, F, FloatField, Model, OuterRef, Q, Subquery, Value
from django.db.models.expressions import Col, NegatedExpression
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import Exact, In
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.test.utils import register_lookup

from django_bolt import BoltAPI, _orm_native, _orm_terminal
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_private_lowering import check_sql, compile_rows

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


def _authors():
    return Author.objects.using(pg.ALIAS)


def _written():
    return BlogPost.objects.filter(author=OuterRef("pk"))


def operands():
    """IN and exact comparisons with a query that needs no outer row."""
    authors, posts = _authors(), BlogPost.objects.using(pg.ALIAS)
    ada = authors.filter(name="Ada")
    published = posts.filter(published=True)
    return [
        posts.filter(author__in=ada),
        posts.filter(author__in=authors.all()),
        posts.filter(author_id__in=ada.values("pk")),
        posts.exclude(author__in=ada),
        posts.exclude(author__in=ada.values_list("id", flat=True), published=False),
        authors.filter(pk__in=published.values("author_id")),
        authors.filter(pk__in=published.values("author")),
        authors.filter(pk__in=published.order_by("title").values("author_id")[1:3]),
        authors.exclude(pk__in=published.values("author_id").distinct()),
        authors.filter(name__in=posts.values("author__name")),
        authors.filter(pk__in=posts.filter(author__name="Ada").values("author_id")),
        authors.filter(pk=published.order_by("title").values("author_id")[:1]),
        posts.filter(author=authors.order_by("name")[1:2]),
        posts.filter(Q(author__in=ada) | Q(title="Pools"), published=True),
        posts.filter(author__in=ada.filter(pk__in=published.values("author_id"))),
        posts.filter(author__in=ada, title__in=posts.filter(published=False).values("title")),
        posts.exclude(author__in=authors.filter(pk__in=[])),
        posts.filter(author__name="Ada", author__in=ada),
        # The operand can also be the Query itself.
        posts.filter(author__in=authors.filter(name="Ada").values("pk").query).distinct(),
    ]


def correlated():
    """EXISTS with a reference to the outer row."""
    authors, posts = _authors(), BlogPost.objects.using(pg.ALIAS)
    written = _written()
    same = Author.objects.filter(pk=OuterRef("author"))
    return [
        authors.filter(Exists(written)),
        authors.filter(~Exists(written)),
        authors.exclude(Exists(written)),
        authors.exclude(~Exists(written)),
        authors.filter(Exists(written.filter(published=True, title__contains="oo"))),
        authors.filter(Exists(written.exclude(title="Loops"))),
        authors.filter(Q(Exists(written.filter(published=False))) | Q(name="Cy")),
        authors.filter(~(Q(Exists(written)) & Q(name="Ada"))),
        authors.filter(Exists(written), name__gt="A").order_by("-name"),
        authors.filter(Exists(written.filter(published=True)), ~Exists(written.filter(published=False))),
        authors.filter(Exists(written)).filter(Exists(written.filter(title="Pools"))),
        authors.filter(Exists(written)).values("name"),
        authors.filter(Exists(BlogPost.objects.all())),
        authors.filter(Exists(BlogPost.objects.filter(published=True))),
        authors.filter(Exists(written.filter(author__name="Ada"))),
        authors.filter(Exists(written.filter(content__gt=F("title")))),
        authors.filter(Exists(written.filter(author__name=OuterRef("name")))),
        authors.filter(Exists(written.filter(author__in=Author.objects.filter(name="Bob")))),
        authors.filter(Exists(written.distinct())),
        authors.filter(Exists(written.values("title")[1:2])),
        posts.filter(Exists(same.filter(name="Ada"))),
        posts.filter(Exists(Author.objects.filter(name=OuterRef("author__name")))),
        posts.filter(Exists(same)).select_related("author"),
        posts.filter(Exists(BlogPost.objects.filter(author=OuterRef("author")).exclude(pk=OuterRef("pk")))),
        authors.filter(Exists(written.filter(Exists(BlogPost.objects.filter(title__gt=OuterRef("title")))))),
        authors.filter(Exists(written.filter(Exists(BlogPost.objects.filter(author=OuterRef(OuterRef("pk"))))))),
        posts.filter(author__in=authors.filter(Exists(written.filter(published=False)))),
        authors.filter(Exists(BlogPost.objects.filter(author_id=OuterRef("pk") + 0))),
    ]


def _values(rows):
    """Compare the annotations too. Two rows of a model are equal if they have the same key."""
    return [
        {name: value for name, value in vars(row).items() if name != "_state"} if isinstance(row, Model) else row
        for row in rows
    ]


def _latest(name):
    return Subquery(_written().order_by("-title").values(name)[:1])


def selected():
    """A subquery as an annotation, then a filter, an ordering or a projection on it."""
    authors, posts = _authors(), BlogPost.objects.using(pg.ALIAS)
    written = _written()
    writer = Author.objects.filter(pk=OuterRef("author"))
    return [
        authors.annotate(latest=_latest("title")),
        authors.annotate(latest=_latest("pk")).order_by("-latest", "name"),
        authors.annotate(latest=_latest("title")).filter(latest="Pools"),
        authors.annotate(latest=_latest("title")).filter(latest__gt="A", name__lt="B").order_by("latest"),
        authors.annotate(latest=_latest("title")).filter(latest__icontains="p"),
        authors.annotate(latest=_latest("title")).filter(latest__isnull=True),
        authors.annotate(latest=_latest("pk")).filter(latest__in=[1, 2, 3]),
        authors.annotate(latest=_latest("id")).filter(Q(latest__gte=1) | Q(name="Cy")).exclude(latest=0),
        authors.annotate(latest=_latest("created_at")).values("name", "latest").order_by("name"),
        authors.annotate(latest=_latest("title")).values_list("latest"),
        authors.annotate(author=_latest("author")).values_list("author", "name").order_by("name"),
        authors.annotate(live=_latest("published")).filter(live=True),
        authors.alias(latest=_latest("title")).filter(latest="Pools"),
        authors.alias(latest=_latest("title")).order_by("latest", "pk"),
        authors.annotate(has=Exists(written)).order_by("has", "name"),
        authors.annotate(has=Exists(written)).filter(has=True),
        authors.annotate(has=Exists(written)).filter(has=False),
        authors.annotate(has=Exists(written)).filter(has__in=[True]),
        authors.annotate(has=~Exists(written)).filter(has=True),
        authors.annotate(has=~Exists(written)).filter(Q(has=False) | Q(name="Cy")).order_by("-name"),
        authors.annotate(has=Exists(written.filter(published=True))).values("name", "has").order_by("name"),
        authors.annotate(has=Exists(BlogPost.objects.all())),
        authors.annotate(has=Exists(written), latest=_latest("title")).filter(name__gt="A", has=True, latest="Pools"),
        authors.filter(Exists(written)).annotate(latest=_latest("title")).filter(latest__lt="Z"),
        authors.annotate(size=Count("posts")).filter(Exists(written)),
        authors.annotate(size=Count("posts")).filter(Exists(written), size__gt=1),
        posts.annotate(writer=Subquery(writer.values("name")[:1])).order_by("writer", "title"),
        posts.filter(author__name="Ada").annotate(writer=Subquery(writer.values("name")[:1])),
        posts.annotate(writer=Subquery(writer.values("name")[:1], output_field=CharField())),
        posts.annotate(known=Exists(writer.filter(Exists(BlogPost.objects.filter(author=OuterRef("pk")))))),
    ]


SHAPES = [operands, correlated, selected]


@pytest.mark.parametrize("shapes", [operands, correlated])
def test_prebuilt_subqueries_keep_django_sql(on_loop, shapes):
    check_sql(shapes())


def test_a_prebuilt_subquery_annotation_uses_the_resolved_compiler(on_loop):
    """A second set of live checks costs more than the compilation of the query."""
    authors, written = _authors(), _written()
    plain = authors.filter(Exists(written))
    prepared = [
        authors.annotate(latest=_latest("title")),
        authors.alias(latest=_latest("title")).filter(latest="Pools"),
        authors.annotate(has=Exists(written)).values("name", "has"),
        authors.annotate(has=~Exists(written)).filter(has=True),
    ]
    for rows in (plain, *prepared):
        _ = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert _orm_native.filtered_plan(plain.all(), "all") is not None
        for i, rows in enumerate(prepared):
            assert [_orm_native.filtered_plan(rows.all(), name) for name in ("all", "count", "exists")] == [None] * 3, i
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("shapes", SHAPES)
def test_new_and_prebuilt_subqueries_return_django_rows(on_loop, shapes):
    prepared = shapes()
    expected = [(rows.count(), rows.exists(), _values(rows)) for rows in shapes()]
    for rows in prepared:
        _ = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for i, (rows, want) in enumerate(zip(shapes(), expected, strict=True)):
                # Exists() builds the Query of its operand when the caller makes it.
                calls.clear()
                assert (await rows.acount(), await rows.aexists(), _values([row async for row in rows])) == want, i
                assert not calls, (i, calls)
        for i, (rows, want) in enumerate(zip(prepared, expected, strict=True)):
            assert (await rows.acount(), await rows.aexists(), _values([row async for row in rows])) == want, i
        for i, (rows, (_, _, want)) in enumerate(zip(shapes(), expected, strict=True)):
            # The replay leaves a Query that Django can compile.
            _ = rows.query
            assert _values([row async for row in rows.all()]) == want, i
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", [operands, correlated])
def test_a_second_read_follows_django(on_loop, shapes):
    """Django's compiler writes caches into the operand that all clones share."""
    prepared = shapes()
    expected = [_values(rows) for rows in prepared]
    fresh = [rows.all() for rows in prepared]
    for rows in fresh:
        assert rows.query.get_compiler(using=pg.ALIAS).as_sql()[0]
    check_sql([rows.all() for rows in fresh], ("all",))
    assert [_values(rows.all()) for rows in fresh] == expected


def test_operands_are_read_when_the_query_runs(on_loop):
    """A caller can change the Query that its clones share."""
    rows = _authors().filter(Exists(_written().filter(title="Loops")))
    copy = rows.all()
    inner = rows.query.where.children[0].lhs.query
    inner.add_q(Q(published=False))
    check_sql([rows, copy], ("all", "count"))
    posts = BlogPost.objects.using(pg.ALIAS).filter(author__in=_authors().filter(name="Ada"))
    posts.query.where.children[0].rhs.clear_where()
    check_sql([posts], ("all", "count"))


def test_a_new_plan_keeps_the_expression_that_the_caller_passed(on_loop):
    names = [name for name in _authors().order_by("name").values_list("name", flat=True) if name != "Cy"]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        test = Exists(_written())
        kept = _authors().filter(test).order_by("name").values_list("name", flat=True)
        negated = ~test
        others = _authors().filter(negated).values_list("name", flat=True)
        test.query.clear_where()
        test.query.set_empty()
        negated.expression.query.set_empty()
        assert [name async for name in kept] == names
        assert [name async for name in others] == ["Cy"]
        _ = kept.query
        assert [name async for name in kept.all()] == names
        return {"ok": True}

    check(api)


def test_locks_in_a_subquery_stay_with_django(on_loop):
    for rows in (
        _authors().filter(Exists(_written().select_for_update())),
        _authors().filter(pk__in=_authors().select_for_update()),
    ):
        assert compile_rows(rows) is None


class LoudExists(Exists):
    def as_sql(self, compiler, connection, **extra):
        return super().as_sql(compiler, connection, template="(EXISTS(%(subquery)s))", **extra)


class QuietQuery(Query):
    pass


def declined():
    authors = _authors()
    posts = BlogPost.objects.using(pg.ALIAS)
    written = _written()
    custom = authors.filter(Exists(written))
    custom.query.where.children[0].lhs.query.__class__ = QuietQuery
    template = authors.filter(Exists(written))
    template.query.where.children[0].lhs.template = "(EXISTS(%(subquery)s))"
    patched = authors.filter(Exists(written))
    vars(patched.query.where.children[0].lhs)["as_sql"] = lambda *_: ("TRUE", ())
    return [
        custom,
        template,
        patched,
        authors.filter(LoudExists(written)),
        authors.filter(Exists(written.none())),
        authors.filter(Exists(written.extra(where=["TRUE"]))),
        authors.filter(Exists(written.filter(title__icontains=OuterRef("name")))),
        authors.filter(Exists(written.union(BlogPost.objects.filter(pk=1)))),
        posts.filter(title__gt=Subquery(posts.values("title")[:1])),
        authors.annotate(latest=Subquery(written.values("pk")[:1], output_field=FloatField())),
        authors.annotate(latest=Subquery(written.none().values("pk")[:1])),
        authors.annotate(has=Exists(written.filter(pk__in=[]))),
        authors.annotate(latest=_latest("pk")).annotate(size=Count("posts")),
        authors.annotate(latest=Subquery(written.values("pk")[:1], template="(%(subquery)s)::text")),
        posts.filter(author__in=authors.filter(name="Ada").values("pk").union(authors.filter(name="Bob").values("pk"))),
    ]


def test_other_subqueries_stay_with_django(on_loop):
    prepared = declined()
    expected = [list(rows.all()) for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (rows, want) in enumerate(zip(prepared, expected, strict=True)):
            assert compile_rows(rows) is None, i
            assert [row async for row in rows] == want, i
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    "owner, name",
    [(Exists, "as_sql"), (Subquery, "as_sql"), (Query, "as_sql"), (RelatedIn, "as_sql"), (In, "process_rhs")],
)
def test_a_replaced_method_leaves_the_read_to_django(on_loop, monkeypatch, owner, name):
    rows = _authors().filter(Exists(_written()), pk__in=_authors().values("pk"))
    posts = BlogPost.objects.using(pg.ALIAS).filter(author__in=_authors().filter(name="Ada"))
    original, calls = getattr(owner, name), []

    def replacement(self, *args, **kwargs):
        calls.append(name)
        return original(self, *args, **kwargs)

    expected = list(posts), list(rows)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, replacement)
            assert [row async for row in posts.all()] == expected[0]
            assert [row async for row in rows.all()] == expected[1]
            fresh = _authors().filter(Exists(_written()), pk__in=_authors().values("pk"))
            assert [row async for row in fresh] == expected[1]
            assert calls
        return {"ok": True}

    check(api)


def test_a_method_replaced_after_filter_applies_to_the_read(on_loop, monkeypatch):
    original, calls = Exists.as_sql, []

    def replacement(self, *args, **kwargs):
        calls.append(1)
        return original(self, *args, **kwargs)

    expected = list(_authors().filter(Exists(_written())))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = _authors().filter(Exists(_written()))
        with monkeypatch.context() as patch:
            patch.setattr(Exists, "as_sql", replacement)
            assert [row async for row in rows] == expected
            assert calls
        return {"ok": True}

    check(api)


def test_a_subquery_of_another_database_raises(on_loop):
    rows = BlogPost.objects.using(pg.ALIAS).filter(author__in=_authors().using("default"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_rows(rows) is None
        for prepared in (rows, BlogPost.objects.using(pg.ALIAS).filter(author__in=_authors().using("default"))):
            with pytest.raises(ValueError, match="different databases"):
                _ = [row async for row in prepared.all()]
        return {"ok": True}

    check(api)


def test_wrong_references_raise_django_errors(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with pytest.raises(Exception, match="Cannot resolve keyword 'nothing'"):
            _authors().filter(Exists(BlogPost.objects.filter(author=OuterRef("nothing"))))
        with pytest.raises(ValueError, match="outer query"):
            _ = [row async for row in BlogPost.objects.using(pg.ALIAS).filter(author=OuterRef("pk"))]
        with pytest.raises(TypeError, match="non-conditional"):
            _authors().filter(F("name"))
        return {"ok": True}

    check(api)


def test_a_custom_exact_lookup_renders_its_own_operand(on_loop):
    """Django compares each condition with True. An application can replace that lookup."""

    class Loud(Exact):
        pass

    rows = _authors().filter(Loud(Exists(_written()), Value(True)))
    expected = list(rows)
    assert _orm_terminal.lower(rows, "all") is None
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [row async for row in rows.all()] == expected
        return {"ok": True}

    check(api)


def test_other_terminals_match_django(on_loop):
    def shapes():
        return [
            _authors().annotate(latest=_latest("title"), has=Exists(_written())).order_by("name"),
            _authors().annotate(latest=_latest("title")).filter(latest="Pools").order_by("name"),
            _authors().filter(Exists(_written())).order_by("name"),
            BlogPost.objects.using(pg.ALIAS).filter(author__in=_authors().filter(name="Ada")).order_by("title"),
        ]

    expected = [
        (
            _values([rows.first(), rows.last(), rows.latest("pk")]),
            rows.aggregate(size=Count("pk")),
            _values(rows[1:3]),
            sorted(rows.in_bulk()),
            _values(rows.filter(pk=rows[0].pk)),
        )
        for rows in shapes()
    ]
    prepared = shapes()
    for rows in prepared:
        _ = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (rows, want) in enumerate(zip(shapes() + prepared, expected * 2, strict=True)):
            assert (
                _values([await rows.afirst(), await rows.alast(), await rows.alatest("pk")]),
                await rows.aaggregate(size=Count("pk")),
                _values([row async for row in rows[1:3]]),
                sorted(await rows.ain_bulk()),
                _values([await rows.aget(pk=want[4][0]["id"])]),
            ) == want, i
        return {"ok": True}

    check(api)


def test_combined_queries_keep_their_subqueries(on_loop):
    def combined():
        authors = _authors()
        return [
            authors.filter(Exists(_written())).union(authors.filter(~Exists(_written()))).order_by("name"),
            authors.filter(Exists(_written().filter(title="Pools")))
            .values_list("name", flat=True)
            .union(authors.filter(pk__in=_authors().filter(name="Cy")).values_list("name", flat=True))
            .order_by("name"),
            authors.annotate(has=Exists(_written()))
            .values_list("name", "has")
            .union(authors.annotate(has=~Exists(_written())).values_list("name", "has"))
            .order_by("name", "has"),
        ]

    expected = [list(rows) for rows in combined()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [[row async for row in rows] for rows in combined()] == expected
        return {"ok": True}

    check(api)


def test_a_custom_lookup_on_the_inner_column_applies(on_loop):
    calls = []

    class Loud(Exact):
        def as_sql(self, compiler, connection):
            calls.append(self.lookup_name)
            return super().as_sql(compiler, connection)

    titles = [author.name for author in _authors().annotate(latest=_latest("title")).filter(latest="Pools")]
    writers = list(_authors().filter(Exists(_written())).values_list("name", flat=True))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        early = _authors().annotate(latest=_latest("title"))
        for owner in (CharField, BlogPost._meta.get_field("title")):
            calls.clear()
            with register_lookup(owner, Loud, lookup_name="exact"):
                for source in (early, _authors().annotate(latest=_latest("title"))):
                    rows = source.filter(latest="Pools")
                    assert [row.name async for row in rows] == titles
            assert calls
        with register_lookup(BooleanField, Loud, lookup_name="exact"):
            calls.clear()
            rows = _authors().annotate(has=Exists(_written())).filter(has=True)
            kept = _authors().filter(Exists(_written()))
            assert [row.name async for row in rows] == writers
            assert calls
        # Django chose the class of the lookup in filter().
        calls.clear()
        assert [row.name async for row in kept] == writers
        assert calls
        return {"ok": True}

    check(api)


def test_a_custom_converter_of_an_annotation_applies(on_loop):
    rows = _authors().annotate(has=Exists(_written())).order_by("name")
    vars(rows.query.annotations["has"])["convert_value"] = lambda value, *_: "yes" if value else "no"
    expected = _values(rows.all())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_rows(rows) is None
        assert _values([row async for row in rows.all()]) == expected
        assert {row["has"] for row in expected} == {"yes", "no"}
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (Exists, "conditional"),
        (Exists, "contains_over_clause"),
        (Exists, "convert_value"),
        (Exists, "copy"),
        (Exists, "get_db_converters"),
        (Subquery, "copy"),
        (NegatedExpression, "contains_aggregate"),
        (NegatedExpression, "copy"),
        (Query, "bump_prefix"),
        (Query, "contains_aggregate"),
        (Query, "convert_value"),
        (Query, "get_db_converters"),
        (Query, "output_field"),
        (Col, "_identity"),
        (WhereNode, "_resolve_leaf"),
        (WhereNode, "_resolve_node"),
    ],
)
def test_a_replaced_method_of_a_subquery_goes_to_django(on_loop, monkeypatch, owner, name):
    part = _authors().annotate(has=~Exists(_written()), latest=_latest("title")).filter(Exists(_written()))
    rows = part.union(part, all=True)
    _ = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_rows(rows.all()) is not None
        prepared = rows.all()
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, property(lambda _: None), raising=False)
            compiled = compile_rows(prepared)
        assert compiled is None
        assert compile_rows(prepared) is not None
        return {"ok": True}

    check(api)
