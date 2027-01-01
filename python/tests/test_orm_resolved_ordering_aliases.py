"""ORDER BY conditions can resolve lookup paths on query annotations."""

from __future__ import annotations

import asyncio

import django
import pytest
from django.db import models
from django.db.models import Case, Count, F, Max, OuterRef, Q, Subquery, When, Window
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Concat, DenseRank, ExtractYear, Lag, Lower, RowNumber
from django.db.models.lookups import GreaterThan
from django.test.utils import register_lookup

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from . import test_orm_resolved_json as json_queries
from .test_models import Author, BlogPost

check = functions.check
postgres = functions.postgres


def priority(**conditions):
    return Case(When(**conditions, then=1), default=0)


@pytest.mark.parametrize(
    ("annotation", "condition"),
    [
        (Count("posts", filter=Q(posts__published=True)), {"total__gt": 2}),
        (Max("posts__created_at"), {"total__year": 2025}),
        (Max("posts__created_at"), {"total__year__gte": 2025}),
        (Max("posts__created_at"), {"total__date__year__gte": 2024}),
        (Max("posts__created_at"), {"total__date__month": 2}),
        (ExtractYear("created_at"), {"total": None}),
        (ExtractYear("created_at"), {"total__gt": 2023}),
        (Window(Lag("name"), order_by="pk"), {"total__isnull": True}),
        (models.Exists(BlogPost.objects.filter(author=OuterRef("pk"))), {"total": True}),
        (Max("posts__created_at"), {"total": None}),
        (Coalesce(Max("posts__created_at"), "created_at"), {"total__isnull": False}),
        (Window(RowNumber(), order_by="pk"), {"total__lte": 3}),
        (Lower("name"), {"total__startswith": "a"}),
        (F("name"), {"total__in": ["A", "B"]}),
        (
            Subquery(BlogPost.objects.filter(author=OuterRef("pk")).values("created_at")[:1]),
            {"total__isnull": True},
        ),
    ],
)
def test_selected_and_hidden_aliases_in_order_conditions(postgres, annotation, condition):
    term = priority(**condition)
    check(postgres, Author.objects.annotate(total=annotation).order_by(term, "pk"))
    check(postgres, Author.objects.alias(total=annotation).order_by(term, "pk").values("name"))


def test_automatic_aggregate_name_and_qualified_group_ordering(postgres):
    grouped = Author.objects.values("pk").annotate(Count("posts"))
    term = priority(posts__count__gt=1)
    check(postgres, grouped.order_by(term, "pk"))
    ranked = grouped.alias(position=Window(DenseRank(), order_by=F("posts__count").desc()))
    check(postgres, ranked.filter(position__lte=5).order_by(term, "pk").values("pk"))


def unexpected(*args, **kwargs):
    pytest.fail("ORDER BY validation or compilation invoked an application hook.")


@pytest.mark.parametrize(
    ("owner", "method"),
    [
        (Count, "__bool__"),
        (Count, "get_lookup"),
        (Count, "get_transform"),
        (models.IntegerField, "get_lookup"),
        (models.IntegerField, "get_prep_value"),
    ],
)
def test_alias_lookup_does_not_call_replaced_hooks(postgres, monkeypatch, owner, method):
    query = Author.objects.annotate(total=Count("posts")).order_by(priority(total__gt=2)).query
    compiler = query.get_compiler(connection=postgres)
    monkeypatch.setattr(owner, method, unexpected, raising=False)
    assert compile_statement(compiler) is None


def test_each_union_operand_uses_its_own_annotation_field(postgres):
    class CustomGt(GreaterThan):
        __init__ = unexpected

    lhs = Author.objects.annotate(total=Count("posts"))
    other_field = models.IntegerField()
    rhs = Author.objects.annotate(total=Count("posts", output_field=other_field))
    combined = lhs.union(rhs).order_by(priority(total__gt=2), "pk")
    if django.VERSION < (6, 1):
        # Older Django tries to append the hidden column to selected=None.
        functions.check_error(postgres, combined.query, TypeError)
    else:
        check(postgres, combined)
    with register_lookup(other_field, CustomGt):
        compiler = combined.query.get_compiler(connection=postgres)
        assert compile_statement(compiler) is None


@pytest.mark.parametrize(
    ("expr", "condition"),
    [
        (F("data"), {"payload__score__gt": 3}),
        (F("data"), {"payload__info__score__gt": 3}),
        (F("data"), {"payload__info__region": "red"}),
        (KeyTextTransform("region", "data"), {"payload__iexact": "red"}),
    ],
)
def test_json_alias_ordering(postgres, expr, condition):
    query = json_queries.Document.objects.annotate(payload=expr).order_by(priority(**condition), "id")
    json_queries.differential(query.query, postgres)


def test_transform_registry_precedes_inferred_output_field(postgres, monkeypatch):
    class CustomGt(GreaterThan):
        __init__ = unexpected

    rows = Author.objects.alias(year=ExtractYear("created_at")).order_by(priority(year__gt=2019))
    compiler = rows.query.get_compiler(connection=postgres)
    monkeypatch.setitem(ExtractYear.class_lookups, "gt", CustomGt)
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize(
    ("factory", "condition"),
    [
        (lambda: models.Avg("posts__id"), {"total__gt": 1.5}),
        (lambda: Window(models.Avg("id"), partition_by="name"), {"total__gt": 2}),
        (lambda: priority(name="Ann"), {"total": 1}),
        (lambda: models.Value("A"), {"total": "A"}),
        (lambda: F("id") + 2, {"total__lt": 3}),
        (lambda: Coalesce(F("id") + 2, 0), {"total__gt": 2}),
        (lambda: Concat(models.Value("Hi "), F("name")), {"total__contains": "n"}),
    ],
)
def test_worker_infers_late_ordering_field(postgres, factory, condition):
    def compiler():
        rows = Author.objects.alias(total=factory()).order_by(priority(**condition), "pk")
        return rows.query.get_compiler(connection=postgres)

    stock = compiler()
    expected = stock.as_sql()
    actual = compiler()

    async def on_loop():
        assert compile_statement(actual) is None
        assert compile_statement(actual, extensions=True) is None

    asyncio.run(on_loop())
    assert "output_field" not in vars(actual.query.annotations["total"])
    sql, params = compile_statement(actual, extensions=True)
    assert (sql, params) == expected
    assert tuple(map(type, params)) == tuple(map(type, expected[1]))
    assert actual.select == stock.select
    assert actual.col_count == stock.col_count
    assert postgres.connection is None


def test_worker_rechecks_lookup_after_type_inference(postgres):
    class CustomGt(GreaterThan):
        __init__ = unexpected

    rows = Author.objects.alias(total=models.Avg("id")).order_by(priority(total__gt=2))
    compiler = rows.query.get_compiler(connection=postgres)
    with register_lookup(models.FloatField, CustomGt):
        assert compile_statement(compiler) is None
        assert compile_statement(compiler, extensions=True) is None


def test_inference_refuses_replaced_output_hook(postgres, monkeypatch):
    rows = Author.objects.alias(total=models.Avg("id")).order_by(priority(total__gt=2))
    compiler = rows.query.get_compiler(connection=postgres)
    monkeypatch.setattr(models.Avg, "_resolve_output_field", unexpected)
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None


def test_chained_transform_checks_each_registry(postgres):
    class CustomYear(ExtractYear):
        __init__ = unexpected

    rows = Author.objects.alias(latest=Max("posts__created_at")).order_by(priority(latest__date__year__gt=2024))
    with register_lookup(models.functions.TruncDate, CustomYear):
        compiler = rows.query.get_compiler(connection=postgres)
        assert compile_statement(compiler) is None
        assert compile_statement(compiler, extensions=True) is None


def test_column_and_alias_paths_have_the_same_transform_guards(postgres):
    term = priority(author__created_at__date__year__gte=2024)
    rows = BlogPost.objects.order_by(term, "pk")
    check(postgres, rows)
    query = json_queries.Document.objects.order_by(priority(data__info__region="red"), "pk").query
    json_queries.differential(query, postgres)

    class CustomYear(ExtractYear):
        __init__ = unexpected

    with register_lookup(models.functions.TruncDate, CustomYear):
        assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
