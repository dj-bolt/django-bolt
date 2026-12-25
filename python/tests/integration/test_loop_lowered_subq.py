"""Subqueries compile natively, with the SQL, the parameters and the rows of Django."""

from __future__ import annotations

import pytest
from django.db.models import Exists, F, OuterRef, Q, Subquery, Value
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import Exact, In
from django.db.models.sql.query import Query

from django_bolt import BoltAPI, _orm_terminal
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


@pytest.mark.parametrize("shapes", [operands, correlated])
def test_prebuilt_subqueries_keep_django_sql(on_loop, shapes):
    check_sql(shapes())


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("shapes", [operands, correlated])
def test_new_and_prebuilt_subqueries_return_django_rows(on_loop, shapes):
    prepared = shapes()
    expected = [(rows.count(), rows.exists(), list(rows)) for rows in shapes()]
    for rows in prepared:
        _ = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for i, (rows, want) in enumerate(zip(shapes(), expected, strict=True)):
                # Exists() builds the Query of its operand when the caller makes it.
                calls.clear()
                assert (await rows.acount(), await rows.aexists(), [row async for row in rows]) == want, i
                assert not calls, (i, calls)
        for i, (rows, want) in enumerate(zip(prepared, expected, strict=True)):
            assert (await rows.acount(), await rows.aexists(), [row async for row in rows]) == want, i
        for i, (rows, (_, _, want)) in enumerate(zip(shapes(), expected, strict=True)):
            # The replay leaves a Query that Django can compile.
            _ = rows.query
            assert [row async for row in rows.all()] == want, i
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", [operands, correlated])
def test_a_second_read_follows_django(on_loop, shapes):
    """Django's compiler writes caches into the operand that all clones share."""
    prepared = shapes()
    expected = [list(rows) for rows in prepared]
    fresh = [rows.all() for rows in prepared]
    for rows in fresh:
        assert rows.query.get_compiler(using=pg.ALIAS).as_sql()[0]
    check_sql([rows.all() for rows in fresh], ("all",))
    assert [list(rows.all()) for rows in fresh] == expected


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
    vars(patched.query.where.children[0].lhs)["as_sql"] = lambda *args: ("TRUE", ())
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
