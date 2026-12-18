"""OrderableAggMixin in Django 5.2 compiles its sources before Func handles constants."""

from __future__ import annotations

import django
import pytest
from django.contrib.postgres import aggregates as pg
from django.db import models
from django.db.models import F, Q, Subquery, Value

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


def _expression(name, source, **options):
    if name == "array":
        return pg.ArrayAgg(source, **options)
    if name == "json":
        return pg.JSONBAgg(source, **options)
    if django.VERSION < (6, 0):
        return pg.StringAgg(source, "|", **options)
    return models.StringAgg(source, Value("|"), **options)


@pytest.mark.parametrize("aggregate", ["array", "json", "string"])
@pytest.mark.parametrize("source", ["empty", "template", "full", "parameter"])
@pytest.mark.parametrize("filter_mode", ["none", "filter", "case", "unconditional_case"])
def test_ordered_aggregate_source_constants_and_parameters(postgres, aggregate, source, filter_mode):
    if filter_mode in ("case", "unconditional_case"):
        postgres.features.supports_aggregate_filter_clause = False
    options = {"order_by": (F("size") + 17).desc()}
    if filter_mode != "none":
        options["filter"] = ~Q(pk__in=[]) if filter_mode == "unconditional_case" else Q(rank__gt=13)
    if source == "full":
        argument = ~Q(pk__in=[])
    elif source == "parameter":
        argument = Value("tag")
    else:
        child = Item.objects.none().order_by().values("label")[:1]
        argument = Subquery(child)
        if source == "template":
            argument = Subquery(child, template="COALESCE((%(subquery)s), 'empty')")
            options["template"] = "COALESCE(" + pg.ArrayAgg.template + ", NULL)"
    expression = _expression(aggregate, argument, **options)
    query = Item.objects.order_by().values("live").annotate(entries=expression).query
    stock = query.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    native = query.clone().get_compiler(connection=postgres)
    actual = compile_statement(native)
    assert actual == expected
    assert [type(item) for item in actual[1]] == [type(item) for item in expected[1]]
    assert native.select[1][1] == stock.select[1][1]
    if django.VERSION < (6, 0) and source != "parameter":
        # An elided aggregate cannot retain the order, filter or delimiter parameters.
        assert actual[1] == ((True,) if source == "full" else ())
    assert postgres.connection is None


@pytest.mark.parametrize("unconditional", [False, True])
def test_non_orderable_empty_source_in_filter_rewrite(postgres, unconditional):
    postgres.features.supports_aggregate_filter_clause = False
    child = Item.objects.none().order_by().values("label")[:1]
    predicate = ~Q(pk__in=[]) if unconditional else Q(rank__gt=13)
    count = models.Count(Subquery(child), filter=predicate)
    query = Item.objects.order_by().values("live").annotate(entries=count).query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(query.clone().get_compiler(connection=postgres))
    assert actual == expected
    # An impossible THEN arm disappears with its filter parameter.
    # A constant-true WHEN makes the empty source the default, eliding Count.
    assert actual[1] == ((0,) if unconditional else ())
