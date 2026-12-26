"""PostgreSQL trigram comparisons apply a bilateral SQL transform to both operands."""

from __future__ import annotations

import pytest
from django.contrib.postgres.lookups import TrigramSimilar, TrigramStrictWordSimilar, TrigramWordSimilar, Unaccent
from django.db.models import Case, F, TextField, Value, When
from django.db.models.functions import Lower
from django.test.utils import register_lookup

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


@pytest.mark.parametrize("lookup", [TrigramSimilar, TrigramWordSimilar, TrigramStrictWordSimilar])
@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize(
    "rhs",
    [
        "Café %_'",
        F("label"),
        Lower("label"),
        Value("café"),
        Case(When(size__gt=10, then="label"), default=Value("café"), output_field=TextField()),
    ],
)
def test_trigrams_keep_unaccent_on_literal_and_expression_operands(postgres, lookup, depth, rhs):
    key = "label__" + "unaccent__" * depth + lookup.lookup_name
    with register_lookup(Item._meta.get_field("label"), Unaccent, lookup):
        qs = Item.objects.filter(**{key: rhs}).values("rank").order_by()
        functions.check(postgres, qs)


def test_trigram_does_not_call_an_application_bilateral_transform(postgres):
    class Custom(Unaccent):
        def as_sql(self, *args, **kwargs):
            raise AssertionError("Application SQL executed during native compilation.")

    with register_lookup(Item._meta.get_field("label"), Custom, TrigramSimilar):
        query = Item.objects.filter(label__unaccent__trigram_similar="café").query
        assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_trigram_declines_nonstandard_bilateral_chain(postgres):
    with register_lookup(Item._meta.get_field("label"), Unaccent, TrigramWordSimilar):
        query = Item.objects.filter(label__unaccent__trigram_word_similar="city").query
        query.where.children[0].bilateral_transforms = [Lower]
        assert compile_statement(query.get_compiler(connection=postgres)) is None
