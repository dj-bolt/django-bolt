"""Only stock PostgreSQL transforms can be resolved on the loop during ordering."""

from __future__ import annotations

import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField, DateTimeRangeField, HStoreField, array, hstore, ranges
from django.contrib.postgres.lookups import Unaccent
from django.db import models
from django.db.models import F
from django.test.utils import register_lookup

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres
check = functions.check


class Appointment(models.Model):
    label = models.CharField(max_length=40)
    period = DateTimeRangeField()
    starts = ArrayField(models.DateTimeField())
    dates = ArrayField(DateTimeRangeField())
    opened = models.DateTimeField()
    info = HStoreField()

    class Meta:
        app_label = "contrib_order_paths"


@pytest.mark.parametrize(
    "key",
    [
        "period__startswith",
        "period__endswith__date",
        "period__startswith__year",
        "period__lower_inc",
        "period__upper_inc",
        "period__lower_inf",
        "period__upper_inf",
        "period__isempty",
        "starts__0__date__month",
        "starts__0__time",
        "starts__1_3__len",
        "dates__0__startswith__year",
        "info__keys__0",
        "info__values__len",
        "info__startswith",
    ],
)
def test_postgres_order_and_distinct_transform_chains(postgres, key):
    rows = Appointment.objects.values("pk")
    check(postgres, rows.order_by(key))
    check(postgres, rows.order_by(F(key).desc(nulls_last=True)))
    check(postgres, rows.order_by(key).distinct(key))


@pytest.mark.parametrize(
    "column,suffix", [("opened", "year"), ("period", "startswith"), ("info", "city"), ("info", "startswith")]
)
def test_array_annotation_uses_its_element_registrations(postgres, column, suffix):
    rows = Appointment.objects.all()
    for items in [ArrayAgg(column), ArraySubquery(rows.values(column))]:
        check(postgres, rows.annotate(items=items).values("items").order_by(f"items__0__{suffix}"))


def unexpected(*args, **kwargs):
    raise AssertionError("Application hook called while checking ordering.")


class Override(models.Transform):
    lookup_name = "unaccent"
    __init__ = unexpected


def test_order_by_unaccent_checks_constructor_and_nested_lookup(postgres, monkeypatch):
    rows = Appointment.objects.order_by("label__unaccent__unaccent")
    with register_lookup(Appointment._meta.get_field("label"), Unaccent):
        check(postgres, rows)
        with monkeypatch.context() as patch:
            patch.setattr(Unaccent, "__init__", unexpected)
            assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
        check(postgres, rows)
        with register_lookup(Unaccent, Override):
            assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    "path,owner,lookup",
    [
        ("period__startswith__year", ranges.RangeStartsWith, "year"),
        ("starts__0__month", array.IndexTransform, "month"),
        ("info__keys__0", hstore.KeysTransform, "0"),
        ("info__values__len", hstore.ValuesTransform, "len"),
    ],
)
def test_intermediate_transform_can_shadow_output_field(postgres, path, owner, lookup):
    rows = Appointment.objects.order_by(path)
    check(postgres, rows)
    with register_lookup(owner, Override, lookup_name=lookup):
        assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("name", ["starts", "period"])
def test_element_field_transform_is_rechecked(postgres, name):
    field = Appointment._meta.get_field(name)
    key = "starts__0__year" if name == "starts" else "period__endswith__year"
    rows = Appointment.objects.order_by(key)
    check(postgres, rows)
    with register_lookup(field.base_field, Override, lookup_name="year"):
        assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_overridden_endpoint_type_is_not_evaluated(postgres, monkeypatch):
    rows = Appointment.objects.order_by("period__startswith__year")
    check(postgres, rows)
    monkeypatch.setattr(ranges.RangeStartsWith, "output_field", property(unexpected))
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_custom_registry_wins_over_an_hstore_key(postgres):
    rows = Appointment.objects.order_by("info__startswith")
    check(postgres, rows)
    with register_lookup(Appointment._meta.get_field("info"), Override, lookup_name="startswith"):
        assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_cached_column_cannot_redirect_range_ordering(postgres, monkeypatch):
    rows = Appointment.objects.order_by("period__startswith")
    field = Appointment._meta.get_field("period")
    replacement = DateTimeRangeField()
    check(postgres, rows)
    with register_lookup(replacement, Override, lookup_name="startswith"):
        monkeypatch.setattr(field.cached_col, "output_field", replacement)
        assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
