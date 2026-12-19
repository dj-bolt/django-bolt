"""Exercise PostgreSQL casts and date/time transforms through the native plan and replay."""

from __future__ import annotations

from datetime import date, time, timedelta, timezone, tzinfo

import pytest
from django.db import models
from django.db.models import Q
from django.db.models.functions import ExtractHour, ExtractMonth, TruncDate
from django.db.models.lookups import GreaterThan
from django.test import override_settings
from django.test.utils import register_lookup
from django.utils.timezone import override

from django_bolt import _orm_postgres
from django_bolt._orm_native import _filter_plan, _Pending
from django_bolt._orm_schema import schema_for

from .test_orm_differential import POSTGRES, assert_compiles


class Event(models.Model):
    stamp = models.DateTimeField(null=True)
    day = models.DateField(null=True)
    start = models.TimeField(null=True)
    owner = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="+")

    class Meta:
        app_label = "orm_temporal"


@pytest.mark.parametrize(
    "condition",
    [
        Q(pk__iexact="0012"),
        Q(stamp__startswith="2005"),
        Q(day__icontains="12%_\\"),
        Q(day__week_day=7) | Q(day__iso_week_day=1),
        Q(day__quarter__in=[1, 3, 1]) & ~Q(day__week__lte=27),
        Q(stamp__month__gt=7),
        Q(stamp__day__gte=27),
        Q(stamp__hour__lt=8),
        Q(stamp__minute__lte=0),
        Q(start__hour=5),
        Q(start__minute__range=(1, 30)),
        Q(start__second=56, day__day__gt=2) | Q(pk=3),
        Q(start__second__in=[12, 3, 3, None]),
        Q(start__second__isnull=False),
        Q(stamp__month=None),
        Q(stamp__date=date(2005, 7, 27)),
        Q(stamp__date__range=(date.min, date.max)),
        Q(stamp__time__lt=time(12, 34, 56, 789123)),
        Q(stamp__time__in=(time.min, time.max, None)),
        Q(stamp__date__week__gt=10) | Q(stamp__time__hour=5),
    ],
)
@pytest.mark.parametrize("exclude", [True, False])
@override_settings(USE_TZ=False)
def test_postgresql_extracts_and_pattern_casts(condition, exclude):
    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (condition,), {}, exclude)
    assert plan is not None
    assert schema.can_filter(plan.lookups()) and schema.accepts(plan.lookups())
    query = (Event.objects.exclude(condition) if exclude else Event.objects.filter(condition)).query
    assert_compiles(plan, "all", query)
    assert_compiles(plan, "exists", query.exists())
    assert (
        _Pending(Event, schema, plan).resolve().get_compiler(connection=POSTGRES).as_sql()
        == query.get_compiler(connection=POSTGRES).as_sql()
    )


@override_settings(USE_TZ=False)
def test_replay_chained_keyword_transform():
    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (), {"stamp__month__gt": 7}, False)
    pending = _Pending(Event, schema, plan)
    expected = Event.objects.filter(stamp__month__gt=7).query.get_compiler(connection=POSTGRES).as_sql()
    assert pending.resolve().get_compiler(connection=POSTGRES).as_sql() == expected


@pytest.mark.parametrize("source", ["field", "transform", "integer"])
@override_settings(USE_TZ=False)
def test_changed_extract_registration_preserves_original_query(source):
    class CustomMonth(models.Transform):
        lookup_name = "month"

        def __init__(self, *args, **kwargs):
            raise AssertionError("A late transform registration changed an existing query.")

    class CustomGreaterThan(GreaterThan):
        def __init__(self, *args, **kwargs):
            raise AssertionError("A late lookup registration changed an existing query.")

    field = Event._meta.get_field("stamp")
    owner, replacement = {
        "field": (field, CustomMonth),
        "transform": (ExtractMonth, CustomGreaterThan),
        "integer": (ExtractMonth.output_field, CustomGreaterThan),
    }[source]
    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (), {"stamp__month__gt": 7}, True)
    expected = Event.objects.exclude(stamp__month__gt=7).query.get_compiler(connection=POSTGRES).as_sql()
    with register_lookup(owner, replacement):
        assert not schema.can_filter(plan.lookups())
        assert not schema.accepts(plan.lookups())
        query = _Pending(Event, schema, plan).resolve()
        assert query.get_compiler(connection=POSTGRES).as_sql() == expected
    assert schema.can_filter(plan.lookups()) and schema.accepts(plan.lookups())


def test_extract_hooks_and_invalid_transforms_stay_with_django(monkeypatch):
    def unexpected(*args):
        raise AssertionError("The native plan called an application hook.")

    schema = schema_for(Event)
    for name, value in [
        ("day__hour", 12),
        ("start__month", 12),
        ("day__date", date(2025, 2, 1)),
        ("stamp__date__hour", 12),
        ("stamp__time__day", 12),
        ("owner__iexact", "12"),
        ("start__hour__gt", "12"),
        ("start__hour__lt", 2**50),
        ("start__hour__other", 1),
    ]:
        assert schema.plan.filter(Q, (), {name: value}, False) is None
    plan = schema.plan.filter(Q, (), {"start__hour": 12}, False)
    with monkeypatch.context() as patch:
        patch.setattr(ExtractHour, "as_postgresql", unexpected, raising=False)
        assert not schema.can_filter(plan.lookups())
        assert not schema.accepts(plan.lookups())
    with monkeypatch.context() as patch:
        patch.setattr(POSTGRES.ops, "time_extract_sql", unexpected)
        assert _orm_postgres.integer_adapters(POSTGRES, plan.lookups()) is None


@override_settings(USE_TZ=True)
def test_datetime_extract_uses_active_zone_for_each_execution():
    condition = (
        Q(stamp__second__lt=42)
        | ~Q(stamp__month__in=[1, 5])
        | Q(stamp__date__gte=date(2025, 1, 1))
        | Q(stamp__time__second__gt=30)
    )
    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (condition,), {}, False)
    query = Event.objects.filter(condition).query
    assert plan is not None and schema.can_filter(plan.lookups())
    for zone in ("Europe/Paris", timezone(timedelta(hours=5, minutes=30)), "UTC"):
        with override(zone):
            adapters = _orm_postgres.integer_adapters(POSTGRES, plan.lookups())
            assert schema.accepts(plan.lookups())
            actual = plan.compile("all", adapters)
            expected = query.get_compiler(connection=POSTGRES).as_sql()
            assert actual == expected
            assert [type(v) for v in actual[1]] == [type(v) for v in expected[1]]
    with override_settings(USE_TZ=False):
        assert not schema.accepts(plan.lookups())


@override_settings(USE_TZ=True)
def test_custom_tzinfo_is_never_called_by_native_extract():
    class CustomZone(tzinfo):
        def tzname(self, dt):
            raise AssertionError("Called a custom tzinfo hook.")

    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (), {"stamp__minute__lte": 30}, False)
    with override(CustomZone()):
        assert _orm_postgres.integer_adapters(POSTGRES, plan.lookups()) is None


@override_settings(USE_TZ=False)
def test_joined_cast_and_extract_keep_original_lookup_on_replay():
    class CustomMonth(models.Transform):
        lookup_name = "month"

        def __init__(self, *args, **kwargs):
            raise AssertionError("A registration on the date cast replaced an existing transform.")

    kwargs = {"owner__stamp__date__month__gt": 6}
    schema = schema_for(Event)
    state, plan = _filter_plan(_Pending(Event, schema, schema.plan), (), kwargs, False)
    query = Event.objects.filter(**kwargs).query
    assert state.schema.can_filter(plan.lookups()) and state.schema.accepts(plan.lookups())
    assert_compiles(plan, "all", query)
    expected = query.get_compiler(connection=POSTGRES).as_sql()
    pending = state._replace(plan=plan)
    assert pending.resolve().get_compiler(connection=POSTGRES).as_sql() == expected
    with register_lookup(TruncDate.output_field, CustomMonth):
        assert not state.schema.can_filter(plan.lookups())
        assert not state.schema.accepts(plan.lookups())
        assert pending.resolve().get_compiler(connection=POSTGRES).as_sql() == expected


@pytest.mark.parametrize("temporal_first", [True, False])
@pytest.mark.parametrize("owner", [Event._meta.pk, ExtractMonth.output_field])
@override_settings(USE_TZ=False)
def test_mixed_lookups_notice_late_registrations_in_either_order(temporal_first, owner):
    class CustomGreaterThan(GreaterThan):
        def __init__(self, *args, **kwargs):
            raise AssertionError("A late registration changed a prepared filter.")

    month = Q(day__month__gt=4)
    pk = Q(pk__gt=3)
    condition = month & pk if temporal_first else pk & month
    schema = schema_for(Event)
    plan = schema.plan.filter(Q, (condition,), {}, False)
    expected = Event.objects.filter(condition).query.get_compiler(connection=POSTGRES).as_sql()
    with register_lookup(owner, CustomGreaterThan):
        assert not schema.can_filter(plan.lookups())
        assert not schema.accepts(plan.lookups())
        query = _Pending(Event, schema, plan).resolve()
        assert query.get_compiler(connection=POSTGRES).as_sql() == expected
    assert schema.can_filter(plan.lookups())
    assert schema.accepts(plan.lookups())
    assert_compiles(plan, "all", Event.objects.filter(condition).query)
