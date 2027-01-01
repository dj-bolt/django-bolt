"""Keep application hooks out of native compilation of resolved expressions."""

from __future__ import annotations

from copy import copy

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import functions as fn

from django_bolt import _orm_native
from django_bolt._orm_eligibility import can_compile
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    connection = DatabaseWrapper({"OPTIONS": {}})
    connection.pg_version = 180000
    yield connection
    assert connection.connection is None


def check(query, postgres):
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected


def unexpected(*args, **kwargs):
    raise AssertionError("Eligibility checks must never run the application hook")


@pytest.mark.parametrize("hook", ["as_postgresql", "get_source_expressions", "convert_value"])
def test_recheck_nested_expression_after_compilation(postgres, hook):
    query = (
        Item.objects.annotate(
            result=models.Case(
                models.When(rank__gt=0, then=fn.Lower("label")),
                default=models.F("label"),
            )
        )
        .values("result")
        .query
    )
    check(query, postgres)
    inner = query.annotations["result"].cases[0].result
    setattr(inner, hook, unexpected)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_recheck_subquery_class_hook_after_compilation(postgres, monkeypatch):
    labels = Item.objects.filter(uid=models.OuterRef("uid")).annotate(key=fn.Upper("label")).values("key")
    query = Item.objects.annotate(key=models.Subquery(labels[:1])).values("key").query
    check(query, postgres)
    monkeypatch.setattr(fn.Upper, "as_postgresql", unexpected, raising=False)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("extra", [{}, {"template": "TRIM(%(function)s(%(expressions)s))"}])
def test_function_options_must_still_match_constructor(postgres, extra):
    query = Item.objects.annotate(key=fn.Lower("label", **extra)).values("key").query
    check(query, postgres)
    query.annotations["key"].extra["template"] = "UPPER(%(expressions)s)"
    assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_col_with_distinct_output_field_requires_separate_validation(postgres):
    query = Item.objects.values("label").query
    check(query, postgres)
    column = copy(query.select[0])
    column.output_field = models.TextField()
    column.output_field.get_db_prep_value = unexpected
    query.select = (column,)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("container", [set, frozenset])
def test_cycle_does_not_hide_unsupported_set_members(postgres, container):
    class Token:
        __iter__ = unexpected
        __bool__ = unexpected

    query = Item.objects.annotate(key=fn.Lower("label")).values("key").query
    recursive = []
    recursive.append({"self": recursive, "nested": query.annotations["key"]})
    query.application_metadata = recursive
    compiler = query.get_compiler(connection=postgres)
    assert can_compile(compiler)
    recursive.insert(0, container([Token()]))
    assert not can_compile(compiler)


@pytest.mark.parametrize("expression", [models.F("rank") + 1, models.Count("uid"), fn.Lower("label")])
def test_shared_annotation_rechecks_cached_converter(postgres, expression):
    query = Item.objects.values("live").annotate(result=expression).order_by().query
    selected = query.annotations["result"]
    selected.get_db_converters(postgres)
    check(query, postgres)
    sibling = query.clone()
    check(sibling, postgres)

    # A caller can replace a converter after the original query was evaluated.
    selected.convert_value = unexpected
    for source in (query, sibling):
        assert compile_statement(source.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("hook", ["as_postgresql", "get_source_expressions", "convert_value"])
def test_cached_grouped_expression_still_checks_nested_values(postgres, hook):
    query = Item.objects.values("live").annotate(total=models.Sum(models.F("rank") + 1)).order_by().query
    aggregate = query.annotations["total"]
    aggregate.get_db_converters(postgres)
    arithmetic = aggregate.source_expressions[0]
    arithmetic.get_db_converters(postgres)
    check(query, postgres)

    setattr(arithmetic.rhs, hook, unexpected)
    assert compile_statement(query.get_compiler(connection=postgres)) is None
