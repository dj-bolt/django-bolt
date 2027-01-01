"""DISTINCT subqueries expose only their original output columns."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Max, OuterRef, Subquery, Value, Window
from django.db.models.functions import Length, Rank

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_models import Author, BlogPost


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def assert_compiles(query, postgres):
    original = query.clone()
    if query.selected is not None:
        original.selected = query.selected.copy()
    stock = original.get_compiler(connection=postgres)
    expected = stock.as_sql()
    assert '"subquery".' in expected[0]
    compiler = query.get_compiler(connection=postgres)
    actual = compile_statement(compiler)
    assert actual == expected
    assert [type(p) for p in actual[1]] == [type(p) for p in expected[1]]
    assert compiler.col_count == stock.col_count
    assert compiler.has_extra_select == stock.has_extra_select
    assert compiler.annotation_col_map == stock.annotation_col_map
    assert postgres.connection is None


@pytest.mark.parametrize(
    "build",
    [
        lambda posts: posts.values("title").order_by("pk"),
        lambda posts: posts.only("title").order_by("author__name"),
        lambda posts: posts.select_related("author").order_by(Length("title")),
        lambda posts: posts.annotate(label=Value("first")).values("label", "title").order_by("author_id"),
        lambda posts: posts.values("author__email").order_by(F("pk").desc()),
        lambda posts: posts.union(posts).values("title").order_by("pk"),
        lambda posts: (
            posts.annotate(position=Window(Rank(), order_by="title")).filter(position=1).values("title").order_by("pk")
        ),
    ],
    ids=["alias", "deferred", "joined", "annotation", "related", "compound", "window"],
)
def test_ordering_columns_remain_in_the_inner_query(postgres, build):
    query = build(BlogPost.objects.filter(published=True).distinct())[1:4].query
    query.subquery = True
    assert_compiles(query, postgres)


def test_distinct_in_lookup_relabels_joined_ordering_columns(postgres):
    inner = BlogPost.objects.filter(title__contains="a").order_by("author__name").values("pk").distinct()[:2]
    qs = BlogPost.objects.filter(pk__in=inner).exclude(title="b")
    assert_compiles(qs.query, postgres)


def test_correlated_scalar_subquery_preserves_scope_and_parameter_order(postgres):
    inner = (
        BlogPost.objects.filter(author=OuterRef("pk"), title__startswith="A")
        .order_by("-pk")
        .values("title")
        .distinct()[:1]
    )
    qs = Author.objects.annotate(latest=Subquery(inner)).filter(name__contains="a")
    assert_compiles(qs.query, postgres)


@pytest.mark.parametrize("empty", [False, True])
def test_distinct_on_rejects_grouped_queries_only_after_where(postgres, empty):
    posts = BlogPost.objects.annotate(high=Max("id")).distinct("id")
    if empty:
        posts = posts.filter(pk__in=[])
    query = posts.query
    with pytest.raises(EmptyResultSet if empty else NotImplementedError) as stock:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(type(stock.value)) as actual:
        compile_statement(query.get_compiler(connection=postgres))
    assert str(actual.value) == str(stock.value)
