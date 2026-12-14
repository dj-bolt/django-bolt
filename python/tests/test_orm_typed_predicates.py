"""Compare native UUID, decimal and temporal parameters with Django's PostgreSQL compiler."""

from __future__ import annotations

import datetime as datetime_module
import decimal as decimal_module
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal, Inexact, Rounded, localcontext
from uuid import UUID, SafeUUID

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Q
from django.test import override_settings
from psycopg.types.numeric import Int2, Int4, Int8

from django_bolt._orm_schema import schema_for


class Record(models.Model):
    key = models.UUIDField(primary_key=True)
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="+")
    day = models.DateField(null=True)
    instant = models.DateTimeField(null=True)
    start = models.TimeField(null=True)
    elapsed = models.DurationField(null=True)
    amount = models.DecimalField(max_digits=24, decimal_places=6, null=True)

    class Meta:
        app_label = "orm_typed"


POSTGRES = DatabaseWrapper({"OPTIONS": {}})
ADAPTERS = (Int2, Int4, Int8)
FIRST = UUID(int=0)
LAST = UUID(int=(1 << 128) - 1)
LEAP_DAY = date(2024, 2, 29)
AWARE = datetime(2024, 2, 29, 12, 34, 56, 123456, tzinfo=UTC)
NAIVE = AWARE.replace(tzinfo=None)
NOON = time(12, 0, 0, 123456)
NEGATIVE = timedelta(microseconds=-1)


def test_replacing_datetime_before_first_use_cannot_enable_subclass_callbacks(monkeypatch):
    calls = []

    class FrozenTime(datetime):
        def __getattribute__(self, name):
            calls.append(name)
            return super().__getattribute__(name)

    value = FrozenTime(2024, 2, 29, tzinfo=UTC)
    root = schema_for(Record).plan
    with monkeypatch.context() as patch:
        patch.setattr(datetime_module, "datetime", FrozenTime)
        result = root.filter(Q, (), {"instant": value}, False)
    assert result is None
    assert calls == []
    assert root.filter(Q, (), {"instant": AWARE}, False) is not None


@pytest.mark.parametrize(
    "expr",
    [
        Q(pk=LAST),
        Q(pk__in=[FIRST, None, LAST, FIRST]) | ~Q(parent_id=LAST),
        Q(parent__in=[FIRST, None]),
        Q(key__range=(FIRST, LAST)),
        Q(day__range=(date.min, date.max)),
        Q(instant=AWARE),
        Q(instant__range=(AWARE, datetime.max.replace(tzinfo=UTC))),
        Q(day__gte=LEAP_DAY) & Q(day__in=[LEAP_DAY, LEAP_DAY, date.max]),
        Q(start=NOON, elapsed=NEGATIVE),
        Q(start__range=(time.min, time.max)) & Q(elapsed__range=(timedelta.min, timedelta.max)),
        Q(start__in=[time.max, None, NOON, NOON]) | Q(elapsed__lt=NEGATIVE),
        Q(elapsed__in=[NEGATIVE, timedelta(), None, timedelta.max, NEGATIVE]) & Q(start__gte=NOON),
    ],
)
def test_typed_filters_match_django(expr):
    schema = schema_for(Record)
    plan = schema.plan.filter(Q, (expr,), {}, True)
    assert plan is not None
    assert schema.can_filter(plan.lookups()) and schema.accepts(plan.lookups())
    query = Record.objects.exclude(expr).query
    expected = query.get_compiler(connection=POSTGRES).as_sql()
    actual = plan.compile("all", ADAPTERS)
    assert actual == expected
    assert [type(value) for value in actual[1]] == [type(value) for value in expected[1]]
    assert plan.steps(Q) == [("exclude", (expr,), {})]


def test_uuid_parameters_are_snapshots_and_keep_their_safety_metadata():
    key = UUID(int=12, is_safe=SafeUUID.safe)
    plan = schema_for(Record).plan.filter(Q, (), {"pk__in": [key, UUID(int=12)]}, False)
    assert plan is not None
    object.__setattr__(key, "int", 34)
    (_, (bound,)) = plan.compile("all", ADAPTERS)
    assert bound.int == 12 and bound.is_safe is SafeUUID.safe
    object.__setattr__(bound, "int", 56)
    replay = plan.steps(Q)[0][2]["pk__in"]
    assert replay == [UUID(int=12), UUID(int=12)]
    assert replay[0].is_safe is SafeUUID.safe and replay[1].is_safe is SafeUUID.unknown


def test_typed_fields_decline_conversions_and_subclasses_without_calling_hooks():
    class CustomUUID(UUID):
        def __getattribute__(self, name):
            raise AssertionError("Called an application UUID method.")

    class CustomDate(date):
        def __getattribute__(self, name):
            raise AssertionError("Called an application date method.")

    malformed = UUID(int=1)
    object.__setattr__(malformed, "int", CustomDate(2024, 1, 1))
    plan = schema_for(Record).plan
    for key in (str(FIRST), 1, object.__new__(CustomUUID), malformed):
        assert plan.filter(Q, (), {"pk": key}, False) is None
    for day in (str(LEAP_DAY), datetime(2024, 2, 29), CustomDate(2024, 2, 29)):
        assert plan.filter(Q, (), {"day": day}, False) is None


def test_uuid_snapshots_do_not_call_replaced_constructors_or_accessors(monkeypatch):
    def unexpected(*args):
        raise AssertionError("Native UUID handling called a replacement hook.")

    key = UUID(int=17)
    root = schema_for(Record).plan
    with monkeypatch.context() as patch:
        for name in ("__init__", "__getattribute__", "__setattr__"):
            patch.setattr(UUID, name, unexpected)
        plan = root.filter(Q, (), {"pk": key}, False)
        assert plan is not None
        params = plan.compile("all", ADAPTERS)[1]
        replay = plan.steps(Q)
    assert params == (key,)
    assert replay == [("filter", (), {"pk": key})]


@pytest.mark.parametrize("use_tz", [True, False])
def test_datetime_in_keeps_aware_and_naive_values_distinct(use_tz):
    with override_settings(USE_TZ=use_tz):
        schema = schema_for(Record)
        values = [AWARE, None, AWARE]
        if not use_tz:
            values.extend((NAIVE, NAIVE))
        expr = Q(instant__in=values) & Q(instant__gte=values[-1])
        plan = schema.plan.filter(Q, (expr,), {}, False)
        assert plan is not None
        assert schema.can_filter(plan.lookups()) and schema.accepts(plan.lookups())
        expected = Record.objects.filter(expr).query.get_compiler(connection=POSTGRES).as_sql()
        actual = plan.compile("all", ADAPTERS)
        assert actual == expected
        assert all(
            type(v) is datetime and v.tzinfo is other.tzinfo for v, other in zip(actual[1], expected[1], strict=True)
        )
        assert plan.steps(Q) == [("filter", (expr,), {})]


@override_settings(USE_TZ=True)
def test_naive_datetime_stays_with_django_to_preserve_its_warning():
    root = schema_for(Record).plan
    assert root.filter(Q, (), {"instant": NAIVE}, False) is None
    assert root.filter(Q, (), {"instant__in": [AWARE, NAIVE]}, False) is None
    with pytest.warns(RuntimeWarning, match="received a naive datetime"):
        Record.objects.filter(instant=NAIVE)


@override_settings(USE_TZ=False)
def test_naive_datetime_plan_is_rechecked_when_timezone_support_changes():
    schema = schema_for(Record)
    plan = schema.plan.filter(Q, (), {"instant": NAIVE}, False)
    assert plan is not None
    lookups = plan.lookups()
    assert schema.can_filter(lookups) and schema.accepts(lookups)
    with override_settings(USE_TZ=True):
        assert not schema.can_filter(lookups)
        assert not schema.accepts(lookups)
        assert schema_for(Record).plan.filter(Q, (), {"instant": NAIVE}, False) is None
    assert schema.can_filter(lookups) and schema.accepts(lookups)


@override_settings(USE_TZ=False)
def test_datetime_declines_folds_conversions_and_timezone_callbacks():
    calls = []

    class CustomDateTime(datetime):
        def __getattribute__(self, name):
            calls.append(name)
            raise AssertionError("Called an application datetime method.")

    class CustomZone(tzinfo):
        def utcoffset(self, dt):
            calls.append("utcoffset")
            raise AssertionError("Called an application timezone method.")

        def __eq__(self, other):
            calls.append("__eq__")
            raise AssertionError("Compared an application timezone.")

    root = schema_for(Record).plan
    for value in (
        LEAP_DAY,
        str(AWARE),
        AWARE.replace(fold=1),
        NAIVE.replace(fold=1),
        CustomDateTime(2024, 2, 29),
        NAIVE.replace(tzinfo=CustomZone()),
        NAIVE.replace(tzinfo=timezone(timedelta(hours=1))),
        NAIVE.replace(tzinfo=timezone(timedelta(0), "GMT")),
    ):
        assert root.filter(Q, (), {"instant": value}, False) is None
    assert calls == []


def test_time_and_duration_decline_nonstandard_values_without_calling_hooks():
    calls = []

    class CustomTime(time):
        def __getattribute__(self, name):
            calls.append(name)
            return super().__getattribute__(name)

    class CustomDuration(timedelta):
        def __getattribute__(self, name):
            calls.append(name)
            return super().__getattribute__(name)

    class CustomZone(tzinfo):
        def utcoffset(self, dt):
            calls.append("utcoffset")
            return None

    root = schema_for(Record).plan
    for value in (
        str(NOON),
        NAIVE,
        CustomTime(12),
        NOON.replace(fold=1),
        NOON.replace(tzinfo=UTC),
        NOON.replace(tzinfo=CustomZone()),
    ):
        assert root.filter(Q, (), {"start__in": [NOON, value]}, False) is None
    for value in (0, str(NEGATIVE), CustomDuration(days=1)):
        assert root.filter(Q, (), {"elapsed__range": (NEGATIVE, value)}, False) is None
    assert calls == []


@pytest.mark.parametrize(
    "expr",
    [
        Q(amount=Decimal("-0.000")),
        Q(amount__gte=10**128 + 7) & Q(amount__lt=Decimal("1.234500E+130")),
        Q(amount__range=(-(10**100), Decimal("0.00000100"))),
        Q(
            amount__in=[
                Decimal("-0.00"),
                0,
                None,
                Decimal("1.000"),
                1,
                Decimal("1E+2"),
                100,
            ]
        ),
        Q(amount__in=[1, Decimal("1.000"), Decimal("-0E+8"), 0]),
    ],
)
def test_decimal_parameters_preserve_type_sign_and_scale(expr):
    schema = schema_for(Record)
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        plan = schema.plan.filter(Q, (expr,), {}, True)
        assert plan is not None and schema.can_filter(plan.lookups()) and schema.accepts(plan.lookups())
        compiler = Record.objects.exclude(expr).query.get_compiler(connection=POSTGRES)
        sql, expected = compiler.as_sql()
        actual, params = plan.compile("all", ADAPTERS)
        assert actual == sql
        assert all(type(value) is Decimal for value in params)
        assert [value.as_tuple() for value in params] == [value.as_tuple() for value in expected]
        assert plan.steps(Q) == [("exclude", (expr,), {})]


def test_decimal_filters_decline_custom_conversions_and_nonfinite_values():
    calls = []

    def unexpected(*args):
        calls.append(True)
        raise AssertionError("The native filter called an application hook.")

    class CustomDecimal(Decimal):
        is_finite = __hash__ = __eq__ = unexpected

    class CustomInt(int):
        __int__ = __index__ = __hash__ = unexpected

    plan = schema_for(Record).plan
    for value in [
        True,
        False,
        1.0,
        "1",
        CustomInt(1),
        CustomDecimal(1),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("-Infinity"),
        Decimal("Infinity"),
    ]:
        assert plan.filter(Q, (), {"amount": value}, False) is None
        assert plan.filter(Q, (), {"amount__in": [Decimal(1), value]}, False) is None
    assert not calls


def test_decimal_class_replaced_after_first_use(monkeypatch):
    schema = schema_for(Record)
    plan = schema.plan.filter(Q, (), {"amount": Decimal("1.5")}, False)
    assert schema.accepts(plan.lookups())
    monkeypatch.setattr(decimal_module, "Decimal", object())
    assert not schema.can_filter(plan.lookups())
    assert not schema.accepts(plan.lookups())
