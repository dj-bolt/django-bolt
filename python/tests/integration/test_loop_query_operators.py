"""Check boolean QuerySet combinations and Django's fallback semantics."""

from __future__ import annotations

import operator

import pytest
from django.db.models import F, Q
from django.db.models.sql.query import Query

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_multivalued import compare_with_django
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_combined_local_predicates_ordering_and_projection(on_loop):
    def queries():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
        left = posts.filter(title__startswith="L")
        right = posts.filter(published=True)
        projected = posts.values_list("title", flat=True).distinct()
        selected = projected.filter(title__contains="oo")
        cases = {
            "intersection": left & right,
            "union": left | right,
            "symmetric difference": left ^ right,
            "chained exclusions": left.exclude(title="Lanes") | right.exclude(title="Loops"),
            "combined groups": (left ^ right) & (left | right),
            "filter after combining": (left | right).filter(~Q(title="Loops")),
            "combine with all": left ^ posts,
            "all on the left": posts | right,
            "empty condition": left | posts.filter(pk__in=[]),
            "right ordering": left | right.order_by("-title"),
            "retain reversed left": left.reverse() | right.order_by(),
            "ignore reversed right": left | right.reverse(),
        }
        result = {name: qs.values_list("title", flat=True) for name, qs in cases.items()}
        result["projected"] = selected | projected.exclude(title="Loops")
        return result

    compare_with_django(queries)


def test_query_operators_preserve_join_scope_errors_and_hooks(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
        # Two posts by Ada satisfy the filters independently.
        ada = authors.filter(posts__title="Lanes") & authors.filter(posts__title="Loops")
        assert [name async for name in ada.values_list("name", flat=True)] == ["Ada"]
        # Django promotes a sliced operand to a subquery on the base manager.
        sliced = (posts[:1] | posts.filter(title="Pools")).using(pg.ALIAS).order_by("title")
        assert [post.title async for post in sliced] == ["Lanes", "Pools"]
        for combine in (operator.and_, operator.or_, operator.xor):
            with pytest.raises(TypeError, match="different base models"):
                combine(authors, posts)
            with pytest.raises(TypeError, match="unique query"):
                combine(posts.distinct(), posts)
            with pytest.raises(TypeError, match="same values"):
                combine(posts.values("title"), posts.values("pk"))
            with pytest.raises(TypeError, match="combined queryset"):
                combine(posts.union(posts), posts)
        with pytest.raises(TypeError, match="slice"):
            operator.and_(posts[:1], posts)

        def custom_combine(self, rhs, connector):
            raise RuntimeError("custom query combination")

        with monkeypatch.context() as patch:
            patch.setattr(Query, "combine", custom_combine)
            with pytest.raises(RuntimeError, match="custom query combination"):
                operator.or_(Author.objects.filter(name="Ada"), Author.objects.filter(name="Bob"))
        return {"ok": True}

    check(api)


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ("filter", ["Cy"]),
        ("and", ["Cy"]),
        ("or", ["Bob", "Cy"]),
        ("xor", ["Bob"]),
    ],
)
def test_existing_predicates_stay_shared_across_new_branches(on_loop, operation, expected):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = Author.objects.using(pg.ALIAS).values_list("name", flat=True)
        left = names.filter(name="Ada")
        right = names.filter(name__in=["Bob", "Cy"])
        if operation == "filter":
            branch = left.filter(pk__gt=0)
        elif operation == "and":
            branch = left & right
        elif operation == "or":
            branch = left | right
        else:
            branch = left ^ right
        ordered = branch.order_by("name")
        clone = left.all()
        # Django clones the WHERE node but shares its existing lookups.
        left.query.where.children[0].rhs = "Cy"
        left.query.add_q(Q(name="Absent"))
        assert [name async for name in clone] == ["Cy"]
        assert [name async for name in ordered] == expected
        assert sorted([name async for name in branch]) == expected
        return {"ok": True}

    check(api)


def test_boolean_query_keeps_the_combine_hook_used_at_construction(on_loop, monkeypatch):
    api = BoltAPI()
    original = Query.combine

    def restrict(query, other, connector):
        original(query, other, connector)
        query.add_q(Q(name="Ada"))

    def names():
        authors = Author.objects.using(pg.ALIAS).values_list("name", flat=True)
        return (authors.filter(name="Ada") | authors.filter(name="Bob")).order_by("name")

    @api.get("/read")
    async def read():
        previous = names()
        with monkeypatch.context() as patch:
            patch.setattr(Query, "combine", restrict)
            assert [name async for name in previous] == ["Ada", "Bob"]
            assert previous.query.get_compiler(using=pg.ALIAS).as_sql()[1] == ("Ada", "Bob")
            current = names()
            assert [name async for name in current] == ["Ada"]
        assert [name async for name in names()] == ["Ada", "Bob"]
        return {"ok": True}

    check(api)


def test_derived_queries_reuse_lookups_but_not_later_predicates(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = Author.objects.using(pg.ALIAS)
        for derive in (
            lambda qs: qs.order_by("name"),
            lambda qs: qs.reverse(),
            lambda qs: qs.distinct(),
            lambda qs: qs[:1],
            lambda qs: qs.annotate(copy=F("name")),
            lambda qs: qs.alias(copy=F("name")),
            lambda qs: qs.filter(name__regex="^[AC]"),
            lambda qs: qs.filter(pk__in=names.values("pk")),
        ):
            source = names.filter(name="Ada")
            branch = derive(source)
            source.query.where.children[0].rhs = "Cy"
            source.query.add_q(Q(name="Absent"))
            assert [item.name async for item in branch] == ["Cy"]
        source = names.filter(name="Ada")
        projected = source.values_list("name", flat=True)
        source.query.where.children[0].rhs = "Cy"
        assert [item async for item in projected] == ["Cy"]
        return {"ok": True}

    check(api)


def test_new_join_reuses_existing_lookups_after_schema_expansion(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        source = BlogPost.objects.using(pg.ALIAS).filter(title="Lanes")
        selected = source.select_related("author")
        names = source.values_list("author__name", flat=True)
        source.query.where.children[0].rhs = "Pools"
        source.query.add_q(Q(title="Absent"))
        assert [post.author.name async for post in selected] == ["Bob"]
        assert [item async for item in names] == ["Bob"]
        return {"ok": True}

    check(api)
