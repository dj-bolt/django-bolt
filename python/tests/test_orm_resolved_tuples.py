"""Order and compare composite keys under different backend capabilities."""

from __future__ import annotations

import django
import pytest
from django.db import NotSupportedError, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Value

from django_bolt import _orm_native, _orm_resolved

from .test_orm_resolved_lookups import Region, differential


class Location(models.Model):
    pk = models.CompositePrimaryKey("country", "region", "code")
    country = models.CharField(max_length=5)
    region = models.SmallIntegerField()
    code = models.IntegerField()

    class Meta:
        app_label = "resolved_lookup"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.parametrize("key", ["pk", "-pk", F("pk"), F("pk").desc(), F("pk").desc(nulls_last=True)])
def test_ordering_each_key_component(postgres, key):
    differential(Location.objects.order_by(key).query, postgres)


@pytest.mark.parametrize("operator", ["exact", "lt", "lte", "gt", "gte"])
@pytest.mark.parametrize("value", [("DK", 4, 2), ("FI", 3, Value(2) + Value(1))])
def test_scalar_conditions_preserve_lexicographic_order(postgres, operator, value):
    postgres.features.supports_tuple_lookups = False
    qs = Location.objects.filter(**{f"pk__{operator}": value})
    differential(qs.query, postgres)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [(5, "PL")],
        [(3, "UK"), (3, "UK"), (5, None), (None, "NL"), (4, "SE")],
        [(3, "UK"), (Value(3) + Value(1), "NL")],
    ],
)
def test_scalar_membership_duplicate_and_missing_values(postgres, rows):
    postgres.features.supports_tuple_lookups = False
    differential(Region.objects.filter(pk__in=rows).query, postgres)
    differential(Region.objects.exclude(pk__in=rows).query, postgres)


@pytest.mark.parametrize("projection", [("pk",), ("number", "country")])
def test_scalar_membership_correlated_subquery(postgres, projection):
    postgres.features.supports_tuple_lookups = False
    rhs = Region.objects.filter(number__gte=12).values(*projection)
    differential(Region.objects.filter(pk__in=rhs).query, postgres)


@pytest.mark.skipif(django.VERSION < (6, 0), reason="New backend feature in Django 6.0")
def test_unsupported_comparison_against_subquery(postgres):
    postgres.features.supports_tuple_comparison_against_subquery = False
    rhs = Region.objects.order_by("pk").values("pk")[:1]
    query = Region.objects.filter(pk__gt=rhs).query
    with pytest.raises(NotSupportedError) as stock:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(NotSupportedError) as native:
        _orm_resolved.compile_statement(query.get_compiler(connection=postgres))
    assert native.value.args == stock.value.args


@pytest.mark.parametrize("row_comparisons", [True, False])
@pytest.mark.parametrize("lookup", ["exact", "gt", "gte", "lt", "lte"])
@pytest.mark.parametrize("correlated", [False, True])
def test_composite_rhs_checks_outer_reference_before_arity(postgres, row_comparisons, lookup, correlated):
    postgres.features.supports_tuple_lookups = row_comparisons
    invalid = Region.objects.filter(**{f"pk__{lookup}": models.OuterRef("number")})
    if correlated:
        invalid = Region.objects.filter(number=models.Subquery(invalid.values("number")[:1]))
    with pytest.raises(ValueError) as stock:
        invalid.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as native:
        _orm_resolved.compile_statement(invalid.query.get_compiler(connection=postgres))
    assert native.value.args == stock.value.args
