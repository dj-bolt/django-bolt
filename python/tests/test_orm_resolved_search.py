"""Compile the same resolved full-text and trigram queries as PostgreSQL Django."""

from __future__ import annotations

import django
import pytest
from django.contrib.postgres import lookups, search
from django.contrib.postgres.functions import TransactionNow
from django.core.exceptions import FieldError
from django.db.models import F, Value

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres
check = functions.check


@pytest.mark.parametrize("config", [None, "english", F("label")])
@pytest.mark.parametrize("mode", ["plain", "phrase", "raw", "websearch"])
def test_query_combination_and_rank(postgres, config, mode):
    vector = search.SearchVector("label", "rank", weight="A", config=config)
    query = search.SearchQuery("apple", config=config, search_type=mode)
    qs = (
        Item.objects.alias(words=vector + search.SearchVector("size"))
        .filter(words=query & ~search.SearchQuery("pear"))
        .annotate(result=search.SearchRank(vector, query, cover_density=True, normalization=2))
        .values("result")
        .order_by()
    )
    check(postgres, qs)


@pytest.mark.parametrize("config", [None, "english", F("label")])
def test_search_inherits_config_for_string_operand(postgres, config):
    qs = Item.objects.alias(words=search.SearchVector("label", config=config)).filter(words="L'amour").order_by()
    check(postgres, qs)


@pytest.mark.parametrize(
    "expression",
    [
        search.SearchRank("label", "apple", weights=[0.1, 0.2, 0.3, 0.4]),
        search.SearchHeadline("label", search.SearchQuery("apple"), config="english"),
        TransactionNow(),
        search.TrigramSimilarity("label", "a %"),
        search.TrigramDistance("label", "b _"),
        search.TrigramWordSimilarity("apple", "label"),
        search.TrigramWordDistance("pear", "label"),
        search.TrigramStrictWordSimilarity("pear", "label"),
        search.TrigramStrictWordDistance("apple", "label"),
    ],
)
def test_postgres_text_functions(postgres, expression):
    check(postgres, Item.objects.annotate(result=expression).values("result").order_by())


@pytest.mark.parametrize(
    "lookup",
    [
        lookups.SearchLookup(F("label"), "apple"),
        lookups.SearchLookup(F("label"), search.SearchQuery("pear", config="english")),
        lookups.TrigramSimilar(F("label"), "apple"),
        lookups.TrigramWordSimilar(F("label"), F("label")),
        lookups.TrigramStrictWordSimilar(F("label"), Value("pear")),
    ],
)
def test_text_search_lookups(postgres, lookup):
    check(postgres, Item.objects.filter(lookup).values("rank").order_by())


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 added Lexeme.")
def test_lexeme_escaping_and_negation_are_one_parameter(postgres):
    terms = ~(search.Lexeme("L'amour", weight="A", prefix=True) & search.Lexeme("a: b | (c)"))
    qs = Item.objects.alias(words=search.SearchVector("label", config="english")).filter(words=terms)
    check(postgres, qs.values("rank").order_by())


def test_custom_search_function_is_declined(postgres, monkeypatch):
    qs = Item.objects.annotate(result=search.SearchVector("label")).values("result").order_by()
    check(postgres, qs)

    def custom_sql(self, compiler, connection):
        raise AssertionError("A custom hook must run only in Django")

    monkeypatch.setattr(search.SearchVector, "as_postgresql", custom_sql, raising=False)
    assert compile_statement(qs.query.clone().get_compiler(connection=postgres)) is None


def test_combined_search_query_needs_an_output_field_only_when_projected(postgres):
    terms = search.SearchQuery("apple") | search.SearchQuery("pear")
    qs = Item.objects.alias(words=search.SearchVector("label")).filter(words=terms).values("rank").order_by()
    check(postgres, qs)
    projected = qs.annotate(result=terms).values("result")
    with pytest.raises(FieldError) as django_error:
        projected.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(FieldError) as native_error:
        compile_statement(projected.query.clone().get_compiler(connection=postgres))
    assert str(native_error.value) == str(django_error.value)
