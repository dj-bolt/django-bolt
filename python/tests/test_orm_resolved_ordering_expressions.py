"""ORDER BY expressions resolve references later than SELECT expressions do."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models import Case, Count, F, Max, OuterRef, Q, Subquery, Value, When, Window
from django.db.models.expressions import ResolvedOuterRef
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import (
    Abs,
    Cast,
    Coalesce,
    Concat,
    ExtractYear,
    Greatest,
    Left,
    Length,
    Lower,
    RowNumber,
    Substr,
    TruncDate,
    Upper,
)
from django.db.models.lookups import Exact, GreaterThan
from django.test.utils import register_lookup

from django_bolt import _orm_native
from django_bolt._orm_eligibility import safe_value
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from . import test_orm_resolved_json as json_queries
from .test_models import Author, BlogPost, Tag

check = functions.check
postgres = functions.postgres


@pytest.mark.parametrize(
    "term",
    [
        Coalesce("author__name", "title"),
        Lower(Coalesce("author__name", "title")),
        Cast("author__id", models.FloatField()),
        F("author__id") + F("pk"),
        models.ExpressionWrapper(F("author__id") * 2, output_field=models.IntegerField()),
        Greatest(F("author__id"), F("pk")),
        ExtractYear("author__created_at"),
        Concat("author__name", Value(" "), "title"),
        Case(When(published=True, then=F("author__name")), default=F("title")),
        GreaterThan(F("author__id"), F("pk")),
        Window(RowNumber(), partition_by="author__name", order_by="pk"),
    ],
)
def test_late_ordering_references(postgres, term):
    check(postgres, BlogPost.objects.order_by(term.desc(nulls_last=True), "pk"))


def test_related_paths_inside_ordering_for_grouped_and_window_queries(postgres):
    term = Coalesce("author__name", "title").desc(nulls_first=True)
    grouped = BlogPost.objects.annotate(total=Count("tags"))
    check(postgres, grouped.order_by(term, "pk"))
    ranked = BlogPost.objects.alias(pos=Window(RowNumber(), order_by="pk")).filter(pos__lte=3)
    check(postgres, ranked.order_by(term, "pk").values("title"))


def test_related_outer_reference_is_scoped_to_the_ordering_expression(postgres):
    ref = OuterRef("author__id")
    query = Author.objects.filter(pk=ref).values("name")[:1]
    check(postgres, BlogPost.objects.order_by(Subquery(query).asc(nulls_last=True), "pk"))
    # The same path has no trusted model outside this order expression.
    assert not safe_value(query.query)
    assert not safe_value(ref)
    assert not safe_value(ResolvedOuterRef("author__id"))


def test_correlated_exists_ordering(postgres):
    posts = BlogPost.objects.filter(author=OuterRef("pk"))
    check(postgres, Author.objects.order_by(models.Exists(posts).desc(), "pk"))


def test_qualified_ordering_on_explicit_extra_table(postgres):
    table = Author._meta.db_table
    qs = BlogPost.objects.extra(tables=[table], order_by=[f"-{table}.name", "pk"])
    check(postgres, qs)
    check(postgres, qs.reverse())
    for term in ("missing.name", f"{table}.name__lower", f"{table}.name + 1", f"{table}.x.y"):
        query = qs.extra(order_by=[term]).query
        assert compile_statement(query.get_compiler(connection=postgres)) is None


def latest_post():
    return Subquery(BlogPost.objects.filter(author=OuterRef("pk")).order_by("-created_at").values("created_at")[:1])


@pytest.mark.parametrize(
    ("annotation", "suffix"),
    [
        (F("created_at"), "year"),
        (Max("posts__created_at"), "month"),
        (Coalesce("created_at", "posts__created_at"), "year"),
        (TruncDate("created_at"), "day"),
        (Window(Max("created_at"), partition_by="name"), "date"),
        (Window(RowNumber(), order_by="pk"), "abs"),
        (Count("posts"), "abs"),
        (F("id") + Value(2), "abs"),
        (Concat("name", Value("!")), "length"),
        (Substr("name", 2, 3), "upper"),
        (Left("name", 1), "length"),
        (Upper("name"), "length"),
        (Lower("name"), "upper__length"),
        (models.ExpressionWrapper(F("created_at"), output_field=models.DateTimeField()), "year"),
        (Value("ab", output_field=models.CharField()), "length"),
        (Case(When(pk=1, then=F("name")), default=Value("other"), output_field=models.CharField()), "length"),
    ],
)
def test_order_by_transformed_annotation(postgres, annotation, suffix):
    with register_lookup(models.CharField, Upper, Length), register_lookup(models.IntegerField, Abs):
        name = f"sortable__{suffix}"
        check(postgres, Author.objects.annotate(sortable=annotation).order_by("-" + name, "pk"))
        check(postgres, Author.objects.alias(sortable=annotation).order_by(F(name).asc(nulls_first=True), "pk"))


def test_scalar_subquery_annotation_output(postgres):
    check(postgres, Author.objects.annotate(latest=latest_post()).order_by("latest__year", "pk"))
    check(postgres, Author.objects.alias(latest=latest_post()).order_by(F("latest__month").desc(), "pk"))
    aggregate = BlogPost.objects.filter(author=OuterRef("pk")).values("author").annotate(value=Max("created_at"))
    check(postgres, Author.objects.annotate(latest=Subquery(aggregate.values("value"))).order_by("latest__month"))
    masked = aggregate.annotate(total=Count("pk")).values("value")
    check(postgres, Author.objects.annotate(latest=Subquery(masked)).order_by("latest__year"))


def unexpected(*args, **kwargs):
    pytest.fail("Eligibility or compilation called an application hook.")


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (Coalesce, "source_expressions"),
        (Coalesce, "copy"),
        (Coalesce, "get_source_expressions"),
        (F, "resolve_expression"),
        (ResolvedOuterRef, "resolve_expression"),
    ],
)
def test_unresolved_inputs_do_not_bind_replaced_methods(postgres, monkeypatch, owner, name):
    name_query = Author.objects.filter(pk=OuterRef("author__id")).values("name")[:1]
    expr = Coalesce(F("author__name"), Subquery(name_query))
    compiler = BlogPost.objects.order_by(expr).query.get_compiler(connection=postgres)
    monkeypatch.setattr(
        owner, name, property(unexpected) if name == "source_expressions" else unexpected, raising=False
    )
    assert compile_statement(compiler) is None


def test_unary_ordering_checks_source_descriptor(postgres, monkeypatch):
    compiler = BlogPost.objects.order_by(Upper("author__name").desc()).query.get_compiler(connection=postgres)
    monkeypatch.setattr(Upper, "source_expressions", property(unexpected), raising=False)
    assert compile_statement(compiler) is None


@pytest.mark.parametrize(
    "condition",
    [
        Q(title=F("author__name")),
        Q(title=Coalesce("author__name", "title")),
        Q(published=True) & (Q(author_id__lt=F("author__id") + 1) | Q(title="new")),
        Q(GreaterThan(F("pk"), F("author__id"))),
        Q(author__created_at__year=2025),
        Q(title__lower="draft"),
    ],
)
def test_case_ordering_resolves_nested_filters(postgres, condition):
    with register_lookup(models.CharField, Lower):
        expr = Case(When(condition, then=Value(0)), default=Value(1))
        check(postgres, BlogPost.objects.order_by(expr, "pk"))


def test_case_ordering_reverse_filters_and_exists(postgres):
    posts = BlogPost.objects.filter(author=OuterRef("pk"))
    expr = Case(When(Q(posts__published=True) | Q(models.Exists(posts)), then=1), default=0)
    check(postgres, Author.objects.order_by(expr))


@pytest.mark.parametrize("passive_getter", [False, True])
def test_case_membership_does_not_evaluate_queryset(postgres, monkeypatch, passive_getter):
    authors = Author.objects.filter(name="Ada")
    expr = Case(When(author__in=authors, then=1), default=0)
    rows = BlogPost.objects.order_by(expr, "pk")
    if passive_getter:
        monkeypatch.setattr(models.QuerySet, "query", _orm_native._resolve)
    for name in ("__bool__", "__len__", "__iter__", "_fetch_all"):
        monkeypatch.setattr(models.QuerySet, name, unexpected)
    check(postgres, rows)
    assert authors._result_cache is None
    assert not safe_value(authors)


@pytest.mark.parametrize("override", ["query", "resolve_expression", "_deferred_filter", "_query"])
def test_case_membership_rejects_queryset_hooks(postgres, monkeypatch, override):
    authors = Author.objects.filter(name="Ada")
    expr = Case(When(author__in=authors, then=1), default=0)
    compiler = BlogPost.objects.order_by(expr).query.get_compiler(connection=postgres)
    if override == "_deferred_filter":

        class Deferred:
            __bool__ = unexpected

        authors._deferred_filter = Deferred()
    else:
        monkeypatch.setattr(models.QuerySet, override, property(unexpected), raising=False)
    assert compile_statement(compiler) is None
    assert authors._result_cache is None


@pytest.mark.parametrize(("owner", "method"), [(Exact, "relabeled_clone"), (Max, "copy")])
def test_case_membership_checks_inner_relabeling(postgres, monkeypatch, owner, method):
    authors = Author.objects.filter(name="Ada").annotate(latest=Max("created_at")).values("id")
    rows = BlogPost.objects.order_by(Case(When(author__in=authors, then=1), default=0))
    check(postgres, rows)
    monkeypatch.setattr(owner, method, unexpected)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_case_ordering_checks_json_lookup_and_adapter(postgres, monkeypatch):
    expr = Case(When(data__region="red", then=1), default=0)
    query = json_queries.Document.objects.order_by(expr).query
    json_queries.differential(query, postgres)

    class CustomExact(Exact):
        __init__ = unexpected

    monkeypatch.setitem(KeyTransform.class_lookups, "exact", CustomExact)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_case_ordering_checks_transform_and_exact_lookup(postgres):
    qs = BlogPost.objects.order_by(Case(When(title__lower="draft", then=0), default=1))

    class CustomExact(Exact):
        __init__ = unexpected

    with register_lookup(models.CharField, Lower):
        for owner in (Lower, models.CharField):
            with register_lookup(owner, CustomExact):
                assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
        with register_lookup(BlogPost._meta.get_field("title"), CustomLower):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("field", ["title", "author__name"])
def test_case_predicates_check_lookup_construction(postgres, monkeypatch, field):
    expr = Case(When(title="draft", then=F(field)), default=F("title"))
    qs = BlogPost.objects.order_by(expr)
    check(postgres, qs)
    with monkeypatch.context() as patch:
        patch.setattr(Exact, "__init__", unexpected)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None

    class CustomExact(Exact):
        __init__ = unexpected

    with register_lookup(models.CharField, CustomExact):
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_annotation_transform_checks_nested_expression_copy(postgres, monkeypatch):
    term = Coalesce(Max("posts__created_at"), "created_at")
    qs = Author.objects.annotate(latest=term).order_by("latest__year")
    check(postgres, qs)
    monkeypatch.setattr(Max, "copy", unexpected)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    ("owner", "name"),
    [(Max, "get_transform"), (Max, "output_field"), (Max, "copy"), (models.DateTimeField, "get_transform")],
)
def test_annotation_transform_hooks_are_checked_before_resolution(postgres, monkeypatch, owner, name):
    qs = Author.objects.annotate(latest=Max("posts__created_at")).order_by(F("latest__year"))
    compiler = qs.query.get_compiler(connection=postgres)
    monkeypatch.setattr(owner, name, property(unexpected) if name == "output_field" else unexpected)
    assert compile_statement(compiler) is None


class CustomLower(models.Transform):
    lookup_name = "lower"
    __init__ = unexpected


def test_nested_related_transform_checks_the_correct_field(postgres):
    qs = BlogPost.objects.order_by(Coalesce("author__name__lower", "title"))
    with register_lookup(models.CharField, Lower):
        check(postgres, qs)
        with register_lookup(Author._meta.get_field("name"), CustomLower):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_correlated_order_by_checks_the_outer_models_lookup(postgres):
    qs = Author.objects.filter(name=OuterRef("author__name__lower")).values("pk")[:1]
    order = BlogPost.objects.order_by(Subquery(qs))
    with register_lookup(models.CharField, Lower):
        check(postgres, order)
        with register_lookup(Author._meta.get_field("name"), CustomLower):
            assert compile_statement(order.query.get_compiler(connection=postgres)) is None


def test_mixed_model_operands_check_nested_expression_paths(postgres):
    combined = Author.objects.union(Tag.objects.all()).values("id").order_by(Coalesce("name__lower", Value("")))
    with register_lookup(models.CharField, Lower), register_lookup(Tag._meta.get_field("name"), CustomLower):
        assert compile_statement(combined.query.get_compiler(connection=postgres)) is None


def test_transform_registered_on_annotation_overrides_the_output_field(postgres):
    qs = Author.objects.annotate(sortable=Upper("name")).order_by(F("sortable__lower"))
    with register_lookup(models.CharField, Lower):
        check(postgres, qs)
        with register_lookup(Upper, CustomLower):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
