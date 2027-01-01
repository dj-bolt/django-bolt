"""Compare resolved PostgreSQL arrays, hstore and ranges with unmodified Django."""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal

import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import (
    ArrayField,
    BigIntegerRangeField,
    DateRangeField,
    DateTimeRangeField,
    DecimalRangeField,
    HStoreField,
    IntegerRangeField,
    RangeBoundary,
    array,
    hstore,
    ranges,
)
from django.db import models
from django.db.backends.postgresql.psycopg_any import Range
from django.db.models import F, OuterRef, Value
from django.db.models.functions import Cast
from django.test.utils import isolate_apps

from django_bolt._orm_eligibility import can_bind
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres
check = functions.check


@pytest.fixture(scope="module")
def entries():
    with isolate_apps("tests"):

        class Entry(models.Model):
            numbers = ArrayField(models.IntegerField(), size=3, null=True)
            grid = ArrayField(ArrayField(models.CharField(max_length=10)))
            metadata = HStoreField()
            ages = IntegerRangeField()
            totals = BigIntegerRangeField()
            prices = DecimalRangeField()
            dates = DateRangeField()
            times = DateTimeRangeField()
            score = models.SmallIntegerField()
            amount = models.FloatField()
            day = models.DateField()
            timestamp = models.DateTimeField()

            class Meta:
                app_label = "tests"

        yield Entry.objects


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("numbers", []),
        ("numbers__exact", [None]),
        ("numbers__contains", [F("pk"), None, 8]),
        ("numbers__contained_by", Value([4, 5], output_field=ArrayField(models.IntegerField()))),
        ("numbers__overlap", [4, 5]),
        ("numbers__in", [[1, 3], [1, 3], [None]]),
        ("numbers__1_3", [2, 3]),
        ("grid", [["one", "two"], ["three", None]]),
        ("grid__0__1", "two"),
        ("grid__0__len", 3),
        ("metadata__owner__icontains", "O'Hara"),
        ("metadata__keys__contains", ["x"]),
        ("metadata__values__len", 2),
        ("metadata__contains", {"a": "b"}),
        ("metadata__contained_by", {"a": "b"}),
        ("metadata__has_keys", ["first", "second"]),
        ("metadata__has_any_keys", ["first", "second"]),
        ("metadata__has_key", "O'Hara"),
    ],
)
def test_array_and_hstore_predicates(entries, postgres, key, value):
    check(postgres, entries.filter(**{key: value}))


def test_array_subqueries_and_slices(entries, postgres):
    others = entries.filter(pk=OuterRef("pk")).values("numbers")
    check(postgres, entries.filter(numbers__overlap=others))
    check(postgres, entries.filter(numbers__in=others))
    check(postgres, entries.annotate(items=ArraySubquery(others)))
    check(postgres, entries.annotate(tail=F("numbers")[1:], middle=F("numbers")[1:3]))
    value = Value([2, 3], output_field=ArrayField(models.IntegerField()))
    check(postgres, entries.annotate(items=value).filter(items__len=2))


@pytest.mark.parametrize("key", ["numbers__1", "numbers__len", "grid__0__1", "metadata__owner", "metadata__keys"])
def test_order_by_transform(entries, postgres, key):
    check(postgres, entries.order_by(key, "pk"))


@pytest.mark.parametrize("key", ["ids__0", "-ids__1_3", "ids__len"])
def test_order_by_array_aggregate_transform(entries, postgres, monkeypatch, key):
    qs = entries.values("day").annotate(ids=ArrayAgg("id")).order_by(key)
    check(postgres, qs)
    monkeypatch.setitem(ArrayField.class_lookups, key.split("__")[1], unexpected)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_explicit_index_cast(entries, postgres):
    expression = models.expressions.RawSQL("string_to_array(%s, ',')", ["1,2"])
    element = array.IndexTransform(1, models.IntegerField, expression)
    check(postgres, entries.filter(numbers__0=Cast(element, output_field=models.IntegerField())))


def test_prepared_array_elements_are_not_converted_again(postgres):
    calls = []

    class Element(models.SmallIntegerField):
        def get_prep_value(self, value):
            calls.append(value)
            return int(value)

    with isolate_apps("tests"):

        class Batch(models.Model):
            numbers = ArrayField(Element())

            class Meta:
                app_label = "tests"

        qs = Batch.objects.filter(numbers__contains=["1", "2"])
        assert calls == ["1", "2"]
        check(postgres, qs)
        assert calls == ["1", "2"]

        # IN still binds individual elements. A prepared lookup on the same
        # column cannot authorize those user conversions on the event loop.
        qs = qs.filter(numbers__in=[["3"]])
        before = list(calls)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
        assert calls == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ages", 1),
        ("totals", 10**12),
        ("prices", Decimal("1.25")),
        ("dates", date(2024, 1, 2)),
        ("times", datetime(2024, 1, 2, tzinfo=UTC)),
    ],
)
def test_range_parameters_and_casts(entries, postgres, name, value):
    interval = Range(value, None)
    for lookup, arg in (("contains", value), ("contains", interval), ("overlap", interval), ("startswith", value)):
        check(postgres, entries.filter(**{f"{name}__{lookup}": arg}))
    output = entries.model._meta.get_field(name)
    check(postgres, entries.annotate(test=Value(interval, output_field=output)).values("test"))


def test_range_operators_and_bounds(entries, postgres):
    for name in ("fully_lt", "fully_gt", "not_lt", "not_gt", "adjacent_to", "contained_by"):
        check(postgres, entries.filter(**{f"ages__{name}": Range(1, 4)}))
    for name in ("isempty", "lower_inc", "upper_inc", "lower_inf", "upper_inf"):
        check(postgres, entries.filter(**{f"ages__{name}": False}))
    check(postgres, entries.filter(times__contains=F("day"), dates__contains=F("dates")))
    check(postgres, entries.filter(score__contained_by=Range(None, 2), amount__contained_by=Range(0.5, 1.5)))
    bounds = models.ExpressionWrapper(RangeBoundary(False, True), output_field=models.CharField())
    check(postgres, entries.annotate(bounds=bounds))


@pytest.mark.parametrize(
    ("path", "bounds"),
    [
        ("day", Range("2024-01-01", "2024-01-02")),
        ("timestamp__date", Range(None, "2024-01-02")),
        ("timestamp", Range("2024-01-01T23:55", "2024-01-02T00:01+05:30")),
    ],
)
def test_textual_range_bounds_are_bound_unchanged(entries, postgres, path, bounds):
    assert can_bind((bounds,), postgres.Database)
    check(postgres, entries.filter(**{f"{path}__contained_by": bounds}))


def test_range_bounds_reject_string_subclasses_and_custom_timezones(entries, postgres):
    class CustomText(str):
        __str__ = unexpected

    class CustomTimeZone(tzinfo):
        utcoffset = unexpected

    for endpoint in (CustomText("2024-01-01"), datetime(2024, 1, 1, tzinfo=CustomTimeZone())):
        bounds = Range(None, endpoint)
        assert not can_bind((bounds,), postgres.Database)
        qs = entries.filter(timestamp__contained_by=bounds)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_binary_placeholder_and_live_hook(entries, postgres, monkeypatch):
    qs = entries.annotate(payload=Value(None, output_field=models.BinaryField())).values("payload")
    check(postgres, qs)
    monkeypatch.setattr(postgres.ops, "binary_placeholder_sql", unexpected)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_changed_binary_adapter_is_not_called(entries, postgres, monkeypatch):
    qs = entries.annotate(payload=Value(b"bytes", output_field=models.BinaryField())).values("payload")
    monkeypatch.setattr(postgres.Database, "Binary", unexpected)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_array_constructor_respects_separators_and_templates(entries, postgres, monkeypatch):
    qs = entries.filter(numbers__contains=[1, 2])
    check(postgres, qs)
    with monkeypatch.context() as patch:
        patch.setattr(models.Func, "arg_joiner", property(unexpected))
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
    qs.query.where.children[0].rhs.extra["template"] = "array_reverse(ARRAY[%(expressions)s])"
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def unexpected(*args, **kwargs):
    raise AssertionError("An application hook ran during resolved compilation")


def test_range_parameters_reject_nonstandard_endpoints_and_hooks(entries, postgres, monkeypatch):
    assert can_bind((Range(1, 2),), postgres.Database)
    assert not can_bind((Range(object(), None),), postgres.Database)
    qs = entries.filter(ages__overlap=Range(1, 2))
    with monkeypatch.context() as patch:
        patch.setattr(Range, "upper", property(unexpected))
        assert not can_bind((Range(1, 2),), postgres.Database)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
    monkeypatch.setattr(ranges.RangeContainedBy, "type_mapping", property(unexpected))
    qs = entries.filter(score__contained_by=Range(None, 2))
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    ("path", "factory"),
    [
        ("numbers__1", array.IndexTransformFactory),
        ("numbers__1_3", array.SliceTransformFactory),
        ("metadata__owner", hstore.KeyTransformFactory),
    ],
)
def test_late_ordering_respects_custom_factory(entries, postgres, monkeypatch, path, factory):
    qs = entries.order_by(path)
    check(postgres, qs)
    monkeypatch.setattr(factory, "__call__", unexpected)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_contrib_classes_are_checked_again_after_module_unload(entries, postgres, monkeypatch):
    qs = entries.filter(numbers__contains=[1, 2])
    check(postgres, qs)
    monkeypatch.delitem(sys.modules, array.__name__)
    assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
