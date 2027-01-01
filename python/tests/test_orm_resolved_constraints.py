"""PostgreSQL exclusion validation uses a per-instance operator lookup."""

from __future__ import annotations

import pytest
from django.contrib.postgres.fields import IntegerRangeField, RangeOperators
from django.db import models
from django.db.models.lookups import PostgresOperatorLookup
from django.test.utils import isolate_apps

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


@pytest.fixture
def spans():
    with isolate_apps("tests"):

        class Span(models.Model):
            times = IntegerRangeField()
            group = models.IntegerField()

            class Meta:
                app_label = "tests"

        def conflict(operator):
            rhs = models.Value((3, 7), output_field=Span._meta.get_field("times"))
            overlap = PostgresOperatorLookup(models.F("times"), rhs)
            overlap.postgres_operator = operator
            group = PostgresOperatorLookup(models.F("group"), models.Value(1))
            group.postgres_operator = RangeOperators.EQUAL
            return Span.objects.filter(overlap, group).exclude(pk=5)

        yield conflict


@pytest.mark.parametrize("operator", ["=", "<>", "@>", "<@", "&&", "<<", ">>", "&>", "&<", "-|-"])
def test_exclusion_constraint_operators(postgres, spans, operator):
    expected = spans(operator).query.exists().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(spans(operator).query.exists().get_compiler(connection=postgres))
    assert actual == expected
    assert [(type(v), repr(v)) for v in actual[1]] == [(type(v), repr(v)) for v in expected[1]]
    assert postgres.connection is None


@pytest.mark.parametrize("operator", ["!=", "&& --", "CUSTOM", None])
def test_declines_unknown_exclusion_operator(postgres, spans, operator):
    compiler = spans(operator).query.exists().get_compiler(connection=postgres)
    assert compile_statement(compiler) is None


@pytest.mark.parametrize("per_instance", [True, False])
def test_exclusion_lookup_keeps_custom_processing_on_original_thread(postgres, spans, monkeypatch, per_instance):
    def custom(*args):
        raise AssertionError("A custom lookup hook must run only in Django")

    query = spans(RangeOperators.OVERLAPS).query.exists()
    target = query.where.children[0] if per_instance else PostgresOperatorLookup
    monkeypatch.setattr(target, "process_rhs", custom)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@isolate_apps("tests")
def test_exclusion_on_a_generated_range_checks_its_output_field(postgres, monkeypatch):
    class Span(models.Model):
        bounds = IntegerRangeField()
        adjusted = models.GeneratedField(
            expression=models.F("bounds"), output_field=IntegerRangeField(), db_persist=True
        )

        class Meta:
            app_label = "tests"

    field = Span._meta.get_field("adjusted")
    rhs = models.Value((3, 7), output_field=field.output_field)
    overlap = PostgresOperatorLookup(models.F("adjusted"), rhs)
    overlap.postgres_operator = RangeOperators.ADJACENT_TO
    query = Span.objects.filter(overlap).query.exists()
    assert (
        compile_statement(query.clone().get_compiler(connection=postgres))
        == query.clone().get_compiler(connection=postgres).as_sql()
    )

    def custom(*args):
        raise AssertionError("Generated output field hooks must stay on the original thread")

    monkeypatch.setattr(field.output_field.base_field, "get_db_prep_value", custom)
    assert compile_statement(query.clone().get_compiler(connection=postgres)) is None


def test_replaced_operand_descriptor_is_not_bound_while_compiling(postgres, spans, monkeypatch):
    query = spans(RangeOperators.OVERLAPS).query.exists()
    compiler = query.get_compiler(connection=postgres)

    def custom(*args):
        raise AssertionError("An operand descriptor must stay on the original thread")

    monkeypatch.setattr(PostgresOperatorLookup, "lhs", property(custom), raising=False)
    assert compile_statement(compiler) is None
