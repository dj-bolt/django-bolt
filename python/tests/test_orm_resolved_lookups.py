"""Differential checks for ordinary lookups on already resolved Django queries."""

from __future__ import annotations

import pickle
import re
from datetime import UTC, datetime, time, timedelta, timezone, tzinfo
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q, Value, functions, lookups
from django.db.models.fields import related_lookups
from django.test import override_settings
from django.utils import timezone as django_timezone
from django.utils.functional import SimpleLazyObject
from django.utils.safestring import SafeData, SafeString, mark_safe
from django.utils.timezone import override

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_bind, safe_value
from django_bolt._orm_resolved_lookups import LOOKUP_GUARDS, ordinary


class Sample(models.Model):
    count = models.SmallIntegerField(null=True)
    label = models.CharField(max_length=100, null=True)
    live = models.BooleanField(null=True)
    day = models.DateField()
    instant = models.DateTimeField()
    address = models.GenericIPAddressField()
    token = models.UUIDField()
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="+")

    class Meta:
        app_label = "resolved_lookup"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def differential(query, postgres):
    compiler = query.clone().get_compiler(connection=postgres)
    try:
        expected = query.clone().get_compiler(connection=postgres).as_sql()
    except EmptyResultSet:
        with pytest.raises(EmptyResultSet):
            _orm_resolved.compile_statement(compiler)
    else:
        result = _orm_resolved.compile_statement(compiler)
        assert result == expected
        assert [type(value) for value in result[1]] == [type(value) for value in expected[1]]


@pytest.mark.parametrize("name", ["exact", "contains", "startswith", "iendswith", "iexact", "regex"])
def test_template_string_preserves_adapter_type_and_escaping(postgres, name):
    literal = mark_safe(r"/a%\b_c/東京")
    query = Sample.objects.filter(**{f"label__{name}": literal}).query
    differential(query, postgres)
    assert can_bind((literal,), postgres.Database)


@pytest.mark.parametrize("owner, name", [(SafeData, "__getattr__"), (SafeString, "replace"), (SafeString, "__str__")])
def test_template_string_rechecks_mutable_methods(postgres, monkeypatch, owner, name):
    def trap(*args, **kwargs):
        raise AssertionError("a replaced string method ran during preflight")

    literal = mark_safe("/a/")
    query = Sample.objects.filter(label__startswith=literal).query
    differential(query, postgres)
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, trap, raising=False)
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None
        assert not can_bind((literal,), postgres.Database)
    differential(query, postgres)


def test_template_string_after_pickle_and_introspection(postgres):
    # Earlier imports or tests can populate both caches on the shared type.
    literal = pickle.loads(pickle.dumps(mark_safe("/prefix/")))
    assert type(literal) is SafeString
    _ = SafeString.__annotations__
    differential(Sample.objects.filter(label__startswith=literal).query, postgres)
    assert can_bind((literal,), postgres.Database)


def test_template_string_subclass_is_still_application_code():
    class Custom(SafeString):
        def __str__(self):
            raise AssertionError("a custom string conversion ran during preflight")

    assert not safe_value(Custom("app"))


@pytest.mark.parametrize(
    "expr",
    [
        Q(pk=5, count__gt=2),
        Q(count__gte=1) & ~Q(count__lte=3),
        Q(count__gt=2**16) | Q(pk=12),
        Q(count__lt=2**16) | Q(pk__in=[]),
        Q(count=-(2**16)),
        Q(count__in=[1, 3, None, 1]),
        ~Q(count__in=[1, 3, None, 1]),
        Q(count__range=(-3, 3)),
        Q(count__range=(F("id"), 10)),
        Q(count__in=[1, F("id")]),
        Q(count__gt=F("id") + 1),
        Q(live=True) | Q(live=False),
        Q(live__isnull=True),
        Q(parent__in=[1, 3, 1, None]),
        Q(parent__lt=10) | Q(parent__isnull=False),
        Q(label__iexact="Django_%"),
        Q(label__icontains=r"a_%\b"),
        Q(label__contains=F("label")),
        Q(label__istartswith=Value("a_")),
        Q(label__endswith="abc"),
        Q(label__regex=r"^a.*$") & ~Q(label__iregex="b"),
        Q(address__startswith="127."),
        Q(token=UUID(int=2)),
        Q(token__icontains="abcd"),
        Q(day__year=2024),
        Q(day__iso_year__lte=2023),
        Q(instant__year__gt=2020),
        Q(instant__year__gte=2020),
        Q(instant__year__lt=2020),
        Q(instant__date__month__gte=3),
        Q(instant__time__second__in=[2, 5, 9]),
        Q(day__week_day__lt=6) | Q(instant__hour=11),
    ],
)
def test_resolved_predicate_matches_django(postgres, expr):
    differential(Sample.objects.filter(expr).query, postgres)


@override_settings(USE_TZ=False)
def test_naive_year_bounds(postgres):
    differential(Sample.objects.filter(instant__iso_year=2020).query, postgres)


def test_changed_operators_do_not_reuse_warm_guards(postgres, monkeypatch):
    assert ordinary(postgres)
    for table, name in ((postgres.operators, "regex"), (postgres.pattern_ops, "contains")):
        with monkeypatch.context() as patch:
            patch.setitem(table, name, "LIKE %s")
            assert not ordinary(postgres)
        assert ordinary(postgres)


def test_unsupported_instance_and_class_hooks_are_never_called(postgres, monkeypatch):
    def unexpected(*args):
        raise AssertionError("A modified lookup hook was called.")

    compiler = Sample.objects.filter(count=1).query.get_compiler(connection=postgres)
    with monkeypatch.context() as patch:
        patch.setattr(lookups.IntegerFieldExact, "get_db_prep_lookup", unexpected)
        assert not LOOKUP_GUARDS[lookups.IntegerFieldExact].unchanged()
        assert _orm_resolved.compile_statement(compiler) is None
        differential(Sample.objects.filter(label="hello").query, postgres)
    node = compiler.query.where.children[0]
    monkeypatch.setattr(node, "lookup_name", "lt")
    assert _orm_resolved.compile_statement(compiler) is None


@pytest.mark.parametrize(
    "expression",
    [
        functions.ExtractIsoYear("instant"),
        functions.ExtractIsoWeekDay("day"),
        functions.Extract("instant", "epoch"),
        functions.ExtractMinute("instant", tzinfo=ZoneInfo("Europe/Paris")),
        functions.ExtractSecond(Value(datetime(2024, 2, 29, 23, 45, 1, 123456, tzinfo=UTC))),
        functions.Trunc("instant", "quarter"),
        functions.TruncDate("instant"),
        functions.TruncTime("instant", tzinfo=timezone(-timedelta(hours=3))),
        functions.TruncMinute("instant", output_field=models.TimeField()),
        functions.TruncWeek("day"),
        functions.Now(),
    ],
)
@override_settings(USE_TZ=True)
def test_resolved_calendar_function(postgres, expression):
    query = Sample.objects.annotate(period=expression).values("period").query
    with override("Asia/Kathmandu"):
        differential(query, postgres)


@pytest.mark.parametrize("part", ["hour from x", "day' FROM t)) OR 1=1;--", "unit1", "", "dây", "day\n", "\ud800"])
def test_native_extract_rejects_unsafe_date_part(postgres, part):
    unsafe = functions.Extract("instant", part)
    for query in (
        Sample.objects.annotate(period=unsafe).values("period").query,
        Sample.objects.filter(instant__year=unsafe).query.exists(),
    ):
        with pytest.raises(ValueError, match="Invalid lookup type") as expected:
            query.clone().get_compiler(connection=postgres).as_sql()
        with pytest.raises(ValueError) as actual:
            _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
        assert actual.value.args == expected.value.args
    assert postgres.connection is None


@pytest.mark.parametrize("expression", [functions.Extract, functions.Trunc])
@pytest.mark.parametrize(("source", "unit"), [("day", "day"), (Value(time(4, 30)), "hour")])
@pytest.mark.parametrize("use_tz", [True, False])
def test_invalid_timezone_precedes_unit_validation(postgres, expression, source, unit, use_tz):
    with override_settings(USE_TZ=use_tz):
        temporal = expression(source, unit, tzinfo=ZoneInfo("Australia/Melbourne"))
        query = Sample.objects.annotate(period=temporal).query
        with pytest.raises(ValueError, match="tzinfo can only be used with DateTimeField") as expected:
            query.clone().get_compiler(connection=postgres).as_sql()
        with pytest.raises(ValueError) as actual:
            _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
        assert actual.value.args == expected.value.args
    assert postgres.connection is None


@pytest.mark.parametrize("part", ["ePoch", "iſodow", "iso_year"])
def test_valid_extract_uses_django_case_normalization(postgres, part):
    differential(Sample.objects.annotate(period=functions.Extract("instant", part)).query, postgres)


@pytest.mark.parametrize("instance", [False, True])
def test_extract_validation_respects_backend_rule_overrides(postgres, monkeypatch, instance):
    class Custom:
        def fullmatch(self, value):
            raise AssertionError("Replacement backend validation ran on the loop.")

    owner = postgres.ops if instance else type(postgres.ops)
    monkeypatch.setattr(owner, "_extract_format_re", Custom())
    query = Sample.objects.annotate(period=functions.Extract("instant", "day")).query
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None


class Region(models.Model):
    pk = models.CompositePrimaryKey("number", "country")
    number = models.SmallIntegerField()
    country = models.CharField(max_length=5)

    class Meta:
        app_label = "resolved_lookup"


class Town(models.Model):
    number = models.SmallIntegerField(null=True)
    country = models.CharField(max_length=5, null=True)
    region = models.ForeignObject(
        Region,
        on_delete=models.CASCADE,
        from_fields=("number", "country"),
        to_fields=("number", "country"),
        related_name="+",
    )

    class Meta:
        app_label = "resolved_lookup"


@pytest.mark.parametrize(("model", "field"), [(Town, "region"), (Region, "pk")])
@pytest.mark.parametrize(
    ("lookup", "value"),
    [
        ("exact", (3, "BE")),
        ("lt", (4, "FR")),
        ("lte", (5, "DE")),
        ("gt", (6, "PL")),
        ("gte", (7, "NL")),
        ("isnull", True),
        ("isnull", False),
        ("in", []),
        ("in", [(None, "FI"), (8, None)]),
        ("in", [(8, "IE"), (1, "ES"), (8, "IE"), (2, None)]),
    ],
)
def test_composite_lookup_preserves_field_types(postgres, model, field, lookup, value):
    differential(model.objects.filter(**{f"{field}__{lookup}": value}).query, postgres)


def test_composite_subqueries(postgres):
    subquery = Region.objects.filter(number__gte=12).values("pk")
    differential(Region.objects.filter(pk__in=subquery).query, postgres)
    differential(Region.objects.filter(pk=subquery[:1]).query, postgres)
    differential(Town.objects.filter(region__in=subquery).query, postgres)


@pytest.mark.parametrize("null", [True, False])
def test_composite_related_isnull_in_filtered_join(postgres, null):
    qs = Town.objects.alias(match=models.FilteredRelation("region", condition=Q(region__country="BE")))
    differential(qs.filter(match__isnull=null).query, postgres)


def test_changed_related_tuple_registry_declines_native_rendering(postgres, monkeypatch):
    compiler = Town.objects.filter(region__isnull=True).query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is not None
    monkeypatch.setitem(related_lookups.tuple_lookups, "isnull", lookups.IsNull)
    assert _orm_resolved.compile_statement(compiler) is None


@pytest.mark.parametrize(
    "expression",
    [
        Q(count__lt=2000),
        models.ExpressionWrapper(Q(count__lt=2000), output_field=models.BooleanField()),
        functions.Coalesce(Q(count__lt=2000), Value(False), output_field=models.BooleanField()),
    ],
)
def test_boolean_expression_lhs_preserves_precedence(postgres, expression):
    qs = Sample.objects.annotate(before=expression).filter(before=lookups.LessThan(F("count"), 1900)).values("count")
    differential(qs.query, postgres)


@pytest.mark.parametrize(
    "expr",
    [
        Q(label__range=[]),
        Q(label__range=["A"]),
        Q(label__range=["A", "B", "C"]),
        Q(live__isnull=1),
        Q(parent__isnull="False"),
    ],
)
def test_invalid_predicate_preserves_django_errors(postgres, expr):
    query = Sample.objects.filter(expr).query
    with pytest.raises(ValueError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as actual:
        _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)


def test_in_subquery_respects_explicit_database(postgres):
    base = Sample.objects.filter(count=2).values("pk")
    differential(Sample.objects.filter(pk__in=base.using(postgres.alias)).query, postgres)
    query = Sample.objects.filter(pk__in=base.using("other")).query
    with pytest.raises(ValueError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as actual:
        _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)


def test_scalar_comparison_does_not_allow_composite_pk(postgres):
    query = Region.objects.filter(country__gt=F("pk")).query
    with pytest.raises(ValueError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as actual:
        _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)


@override_settings(USE_TZ=True)
def test_year_bounds_preserve_application_timezone_hooks(postgres, monkeypatch):
    class CustomZone(tzinfo):
        def utcoffset(self, value):
            raise AssertionError("Application timezone must not be called.")

    query = Sample.objects.filter(instant__year=2024).query
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is not None
    with override(CustomZone()):
        assert _orm_resolved.compile_statement(compiler) is None

    def make_aware(*args):
        raise AssertionError("Application timezone hook must not be called.")

    monkeypatch.setattr(django_timezone, "make_aware", make_aware)
    assert _orm_resolved.compile_statement(compiler) is None
    differential(Sample.objects.filter(day__year=2024).query, postgres)


def test_extract_rule_replacement_is_not_evaluated_or_compared(postgres, monkeypatch):
    def forbidden(*args):
        raise AssertionError("Application regex initialization and comparison must stay off the loop.")

    class Pattern(str):
        __hash__ = str.__hash__
        __eq__ = forbidden

    query = Sample.objects.annotate(period=functions.Extract("instant", "day")).query
    for replacement in (SimpleLazyObject(forbidden), re.compile(Pattern("[A-Z_]+"))):
        monkeypatch.setattr(type(postgres.ops), "_extract_format_re", replacement)
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None
