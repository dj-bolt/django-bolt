"""Compare resolved compound statements with PostgreSQL Django's SQL contract."""

from __future__ import annotations

import django
import pytest
from django.core.exceptions import EmptyResultSet
from django.db import DatabaseError
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models import F, IntegerField, Transform, Value

from django_bolt import _orm_native
from django_bolt._orm_postgres import supports_combinations
from django_bolt._orm_resolved import compile_statement
from tests.test_models import Author, Comment, Tag


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def assert_compiles(query, connection):
    stock_query = query.clone()
    if stock_query.selected is not None:
        # Query.clone() shares this map and Django mutates it while adding
        # hidden ordering columns. Keep the two compiler inputs independent.
        stock_query.selected = stock_query.selected.copy()
    stock = stock_query.get_compiler(connection=connection)
    renderer = query.get_compiler(connection=connection)
    try:
        expected = stock.as_sql()
    except EmptyResultSet:
        with pytest.raises(EmptyResultSet):
            compile_statement(renderer)
        return
    actual = compile_statement(renderer)
    assert actual == expected
    assert [type(p) for p in actual[1]] == [type(p) for p in expected[1]]
    assert renderer.col_count == stock.col_count
    assert renderer.has_extra_select == stock.has_extra_select
    assert renderer.annotation_col_map == stock.annotation_col_map
    assert connection.connection is None


@pytest.mark.parametrize("method", ["union", "intersection", "difference"])
@pytest.mark.parametrize("values", [True, False])
@pytest.mark.parametrize("subquery", [True, False])
def test_resolved_combination_operands(postgres, method, values, subquery):
    left = Author.objects.filter(name__startswith="A", pk__in=[2, 3])
    right = Author.objects.exclude(name="Bob").order_by("name")[1:3]
    qs = getattr(left, method)(right, Author.objects.filter(pk__gte=3))
    if values:
        qs = qs.values("email", "name")
    query = qs.order_by("-name")[:4].query
    query.subquery = subquery
    assert_compiles(query, postgres)


@pytest.mark.parametrize("method", ["union", "intersection", "difference"])
@pytest.mark.parametrize("empty_first", [True, False])
def test_resolved_empty_operands_with_slicing(postgres, method, empty_first):
    populated = Author.objects.filter(name="Ada").order_by("id")[:1]
    empty = Author.objects.filter(pk__in=[])
    left, right = (empty, populated) if empty_first else (populated, empty)
    assert_compiles(getattr(left, method)(right)[:1].query, postgres)


def test_resolved_nested_operators_and_projections(postgres):
    names = Author.objects.filter(pk__lt=10).values("name")
    tags = Tag.objects.filter(name__contains="%").values("name")
    qs = names.union(tags, all=True).intersection(tags.difference(names))
    assert_compiles(qs.query, postgres)
    assert_compiles(qs.query.exists(), postgres)


@pytest.mark.parametrize("term", ["col1", "-col1", F("col1"), F("col1").desc()])
def test_explicit_alias_wins_over_generated_name(postgres, term):
    authors = Author.objects.annotate(col1=-F("pk"))
    combined = authors.filter(name="Ada").union(authors.filter(name="Bob"))
    assert_compiles(combined.order_by(term).query, postgres)


@pytest.mark.parametrize("term", ["?", "-?", F("?")])
@pytest.mark.parametrize("combine", [True, False])
def test_random_order_takes_precedence_only_for_the_exact_key(postgres, term, combine):
    authors = Author.objects.annotate(**{"?": F("pk")})
    qs = authors.union(authors) if combine else authors
    query = qs.order_by(term).query
    if combine and term == "?" and django.VERSION < (6, 1):
        # On older releases, the random expression needs a hidden
        # ordering column but add_select_col() has no selected map.
        with pytest.raises(TypeError) as stock:
            query.clone().get_compiler(connection=postgres).as_sql()
        with pytest.raises(TypeError) as actual:
            compile_statement(query.get_compiler(connection=postgres))
        assert actual.value.args == stock.value.args
    else:
        assert_compiles(query, postgres)


def test_resolved_combination_declines_overrides(postgres, monkeypatch):
    qs = Author.objects.all().union(Author.objects.filter(name="Bob"))
    compiler = qs.query.get_compiler(connection=postgres)
    with monkeypatch.context() as patch:
        patch.setattr(postgres.features, "supports_select_union", False)
        assert compile_statement(compiler) is None
    with monkeypatch.context() as patch:
        patch.setattr(postgres.ops, "set_operators", {"union": "CUSTOM UNION"})
        assert compile_statement(compiler) is None
    monkeypatch.setattr(SQLCompiler, "get_combinator_sql", lambda *_: pytest.fail("custom SQL hook"))
    assert compile_statement(compiler) is None


@pytest.mark.parametrize("term", ["-email", "pk", F("email").asc(nulls_last=True)])
def test_hidden_ordering_columns_leave_the_original_selection_untouched(postgres, term):
    left = Author.objects.filter(name="Ada")
    right = Author.objects.filter(name="Bob")
    qs = left.union(right).values("name").order_by(term)
    selected = qs.query.selected.copy()
    assert_compiles(qs.query, postgres)
    assert qs.query.selected == selected
    assert not any(part.annotations for part in qs.query.combined_queries)
    assert_compiles(qs.query, postgres)


def test_hidden_extra_select_ordering_on_different_models(postgres):
    authors = Author.objects.extra(select={"label": "name"})
    tags = Tag.objects.extra(select={"label": "name"})
    qs = authors.union(tags).order_by("label").values_list("pk", flat=True)
    assert_compiles(qs.query, postgres)


def test_hidden_ordering_columns_with_distinct_operands(postgres):
    authors = Author.objects.distinct()
    qs = authors.union(authors).order_by("email", "pk").values_list("name")
    assert_compiles(qs.query, postgres)


def test_explicit_operand_projection_rejects_missing_ordering_column(postgres):
    names = Author.objects.values("name")
    qs = names.union(names).order_by("email")
    with pytest.raises(DatabaseError) as stock:
        qs.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(DatabaseError) as actual:
        compile_statement(qs.query.get_compiler(connection=postgres))
    assert str(actual.value) == str(stock.value)


@pytest.mark.parametrize("method", ["union", "intersection", "difference"])
def test_outer_order_by_uses_the_foreign_key_column(postgres, method):
    comments = Comment.objects.order_by()
    # BlogPost has its own Meta.ordering. On a compound projection Django
    # references the comment's post_id directly by its column alias.
    qs = getattr(comments, method)(comments.filter(pk__lt=2)).order_by("post")
    assert_compiles(qs.query, postgres)


def test_random_ordering_adds_a_column_to_each_operand(postgres):
    authors = Author.objects.all()
    qs = authors.union(authors, all=True).values_list("name").order_by("?")
    assert_compiles(qs.query, postgres)


def test_combined_annotation_transform_raises_before_resolution(postgres):
    class Unreachable(Transform):
        lookup_name = "unreachable"

        def __init__(self, *args, **kwargs):
            pytest.fail("Django rejects the ordering before resolving this transform")

    field = IntegerField()
    field.register_lookup(Unreachable)
    authors = Author.objects.annotate(label=Value(1, output_field=field))
    qs = authors.union(authors).order_by("label__unreachable")
    with pytest.raises(NotImplementedError) as stock:
        qs.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(NotImplementedError) as actual:
        compile_statement(qs.query.get_compiler(connection=postgres))
    assert str(actual.value) == str(stock.value)


def test_constant_ordering_in_a_compound_query_is_cast_on_each_operand(postgres):
    authors = Author.objects.all()
    qs = authors.union(authors, all=True).values("name").order_by(Value(2))
    assert_compiles(qs.query, postgres)


@pytest.mark.parametrize(
    ("owner", "name"),
    [("ops", "set_operators"), ("features", "supports_select_union"), ("features", "supports_parentheses_in_compound")],
)
def test_backend_set_operation_descriptors_are_not_accessed(postgres, monkeypatch, owner, name):
    combined = Author.objects.all().union(Author.objects.filter(pk=2))
    nested = Author.objects.filter(pk__in=combined.values("id"))
    monkeypatch.setattr(type(getattr(postgres, owner)), name, property(lambda _: pytest.fail("custom backend hook")))
    assert not supports_combinations(postgres)
    for qs in (combined, nested):
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_changed_set_operator_is_not_compared_by_application_code(postgres, monkeypatch):
    class CustomOperator:
        def __eq__(self, other):
            pytest.fail("custom operator equality")

    monkeypatch.setitem(postgres.ops.set_operators, "union", CustomOperator())
    assert not supports_combinations(postgres)
    qs = Author.objects.all().union(Author.objects.filter(pk=2))
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
