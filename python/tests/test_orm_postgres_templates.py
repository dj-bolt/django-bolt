"""Contrib Func options supplied at construction must survive expression resolution."""

from __future__ import annotations

import pytest
from django.contrib.postgres import lookups, search
from django.contrib.postgres.functions import RandomUUID, TransactionNow
from django.db import models
from django.db.models import Value

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres


@pytest.mark.parametrize(
    "expr",
    [
        lookups.Unaccent("label", template="LOWER(%(function)s(%(expressions)s))"),
        TransactionNow(template="CURRENT_TIMESTAMP + INTERVAL '%(days)d days'", days=1),
        RandomUUID(template="CAST(GEN_RANDOM_UUID() AS TEXT)"),
        search.TrigramSimilarity("label", "a", template="ABS(%(function)s(%(expressions)s))"),
        search.TrigramWordSimilarity("a", "label", function="SIMILARITY", template="1 - %(function)s(%(field)s)"),
        search.TrigramStrictWordSimilarity("a", "label", template="CEIL(%(function)s(%(field)s))"),
        search.TrigramDistance("label", "a", template="ROUND((%(expressions)s)::numeric, %(precision)d)", precision=2),
        search.TrigramWordDistance("a", "label", arg_joiner=" <-> "),
        search.TrigramStrictWordDistance("a", "label", template="1.0 - (%(expressions)s)"),
        models.Func(
            Value(1),
            Value(2),
            function="ARRAY",
            template="CARDINALITY(%(function)s[%(expressions)s])",
            output_field=models.IntegerField(),
        ),
    ],
)
def test_postgres_literal_options(postgres, expr):
    qs = Item.objects.annotate(metric=expr).values("metric").order_by("metric")
    functions.check(postgres, qs)


@pytest.mark.parametrize("option", ["template", "arg_joiner", "function"])
def test_late_overrides_cannot_replace_constructor_sql(postgres, option):
    class Unexpected(str):
        def __eq__(self, other):
            raise AssertionError("An application object compared SQL fragments.")

    expr = search.TrigramSimilarity("label", "a", template="ABS(%(function)s(%(expressions)s))")
    query = Item.objects.annotate(metric=expr).values("metric").query
    original = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == original
    query.annotations["metric"].extra[option] = Unexpected("LATE")
    assert compile_statement(query.get_compiler(connection=postgres)) is None
