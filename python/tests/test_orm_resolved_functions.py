"""Compare PostgreSQL function output with Django on already resolved queries."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import django
import pytest
from django.contrib.postgres import aggregates as pg
from django.core.exceptions import FieldError
from django.db import NotSupportedError, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q, Value
from django.db.models import functions as fn
from django.db.models.expressions import DatabaseDefault, WindowFrame
from django.db.models.sql import UpdateQuery
from django.utils import deprecation

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item
from .test_orm_resolved_writes import Record
from .test_orm_temporal import Event


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    connection = DatabaseWrapper({"OPTIONS": {}})
    connection.pg_version = 180000
    return connection


def check(postgres, qs):
    expected = qs.query.clone().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(qs.query.clone().get_compiler(connection=postgres))
    assert actual == expected
    assert [(type(v), repr(v)) for v in actual[1]] == [(type(v), repr(v)) for v in expected[1]]
    assert postgres.connection is None


@pytest.mark.parametrize(
    "aggregate",
    [
        models.Count("*"),
        models.Count("uid", distinct=True, filter=Q(size__gte=3) & Q(label__contains="x")),
        models.Count("uid", filter=Q(size__in=[])),
        models.Count("uid", filter=~Q(size__in=[])),
        models.Count("uid", filter=Q()),
        models.Avg(F("size") + 2, filter=Q(rank__lt=7)),
        models.Max("size", default=2),
        models.Min("weight", filter=Q(live=True)),
        models.StdDev("size"),
        models.StdDev("size", sample=True),
        models.Sum("rank", distinct=True, default=1),
        models.Variance("rank", sample=True),
    ],
)
def test_aggregate_arguments_and_filter_parameters(postgres, aggregate):
    qs = Item.objects.values("live").annotate(metric=aggregate).order_by()
    check(postgres, qs)


def test_having_binds_filtered_aggregate_again(postgres):
    qs = (
        Item.objects.filter(rank__gt=1)
        .values("live")
        .annotate(metric=models.Sum(F("size") + 2, filter=Q(label__startswith="b")))
        .filter(Q(metric__gt=7) | Q(rank=5))
        .order_by()
    )
    check(postgres, qs)


@pytest.mark.parametrize(
    "expression",
    [
        fn.Abs("rank"),
        fn.Round("weight", precision=2),
        fn.Mod("weight", 2.0),
        fn.Log(Value(2.0), "weight"),
        fn.Greatest(F("size") + 3, F("size") - 1),
        fn.Least("size", 4),
        fn.Coalesce("label", Value("missing"), output_field=models.TextField()),
        fn.NullIf("size", 0),
        fn.Collate("label", "en-US"),
        fn.Concat("label", Value("!"), "size", output_field=models.TextField()),
        fn.StrIndex("label", Value("needle")),
        fn.SHA256("label"),
        fn.Substr("label", 2, 4),
        fn.Upper(fn.Trim("label")),
        fn.Replace("label", Value("a"), Value("b"), output_field=models.TextField()),
        fn.Length("label"),
        models.Func("rank", function="ABS"),
    ],
)
def test_scalar_functions(postgres, expression):
    check(postgres, Item.objects.annotate(result=expression).values("result").order_by())


@pytest.mark.parametrize("version", [150000, 160000, 180000])
@pytest.mark.parametrize(
    "expression",
    [
        fn.JSONArray(),
        fn.JSONArray("rank", "label", Value(2), fn.Cast("size", models.FloatField())),
        fn.JSONObject(),
        fn.JSONObject(label="label", size=F("size") + 3),
    ],
)
def test_json_postgres_dialect_and_casts(postgres, version, expression):
    postgres.pg_version = version
    check(postgres, Item.objects.annotate(result=expression).values("result").order_by())


@pytest.mark.parametrize(
    "window",
    [
        models.Window(fn.RowNumber()),
        models.Window(fn.DenseRank(), partition_by=F("live"), order_by=["rank", "-size"]),
        models.Window(fn.Lag("size", offset=2, default=0), order_by=F("uid").desc()),
        models.Window(
            models.Avg("size", filter=Q(rank__gt=2)),
            partition_by=[F("rank") + 1, F("label")],
            order_by=F("size").desc(nulls_last=True),
            frame=models.RowRange(start=-2, end=1, exclusion=models.WindowFrameExclusion.TIES),
        ),
        models.Window(models.Sum("rank"), order_by="uid", frame=models.ValueRange(start=None, end=0)),
    ],
)
def test_window_expressions(postgres, window):
    check(postgres, Item.objects.annotate(result=window).values("result").order_by())


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 introduced StringAgg and AnyValue.")
def test_ordered_string_aggregate_has_parameters_inside_the_call(postgres):
    qs = (
        Item.objects.values("live")
        .annotate(
            labels=models.StringAgg("label", Value("|"), order_by=F("size") + 1, filter=Q(rank__lt=8)),
            sample=models.AnyValue("rank"),
        )
        .order_by()
    )
    check(postgres, qs)


@pytest.mark.parametrize(
    "aggregate",
    [
        pg.ArrayAgg("rank", distinct=True),
        pg.ArrayAgg(F("rank") + 2, order_by=(F("rank") + 3).desc(), filter=Q(size__gt=4)),
        pg.JSONBAgg("label", order_by="-rank", filter=Q(size__in=[])),
        pg.JSONBAgg("size", filter=~Q(size__in=[])),
        pg.BoolAnd("live", filter=Q(size=None)),
        pg.BoolOr(Q(rank__gt=2)),
        pg.Corr("rank", "size"),
        pg.CovarPop("rank", "size", sample=True, filter=Q(label__contains="%")),
        pg.RegrCount("rank", "size", filter=Q(rank__gte=2)),
        pg.RegrSlope(F("rank") + 1, F("size") * 2),
    ],
)
def test_postgres_aggregate_parameters_and_ordering(postgres, aggregate):
    qs = Item.objects.values("live").annotate(metric=aggregate).order_by()
    check(postgres, qs)


def test_postgres_string_aggregate_preserves_delimiter(postgres):
    kwargs = {"order_by": F("rank") + 1, "filter": Q(rank__lt=8)}
    if django.VERSION >= (6, 0):
        with pytest.warns(deprecation.RemovedInDjango2028Warning, match="PostgreSQL specific StringAgg"):
            agg = pg.StringAgg("label", Value("|"), **kwargs)
    else:
        agg = pg.StringAgg("label", "|", **kwargs)
    check(postgres, Item.objects.values("live").annotate(labels=agg).order_by())


def test_postgres_aggregate_uses_custom_sql_only_through_django(postgres, monkeypatch):
    qs = Item.objects.values("live").annotate(metric=pg.ArrayAgg("rank")).order_by()
    check(postgres, qs)

    def custom_sql(self, compiler, connection):
        return "ARRAY[1]", []

    monkeypatch.setattr(pg.ArrayAgg, "as_postgresql", custom_sql, raising=False)
    assert compile_statement(qs.query.clone().get_compiler(connection=postgres)) is None


def test_sum_keeps_integer_cast_around_constant_predicate(postgres):
    selected = models.ExpressionWrapper(~Q(pk__in=[]), output_field=models.BooleanField())
    metric = models.Sum(fn.Cast("selected", models.IntegerField()))
    qs = Item.objects.alias(selected=selected).values("live").annotate(metric=metric).order_by()
    check(postgres, qs)


@pytest.mark.parametrize("expression", [F("label") + 1, Value(None)])
def test_projection_resolves_ambiguous_output_types(postgres, expression):
    qs = Item.objects.annotate(result=expression).values("result").order_by()
    with pytest.raises(FieldError) as django_error:
        qs.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(type(django_error.value)) as native_error:
        compile_statement(qs.query.clone().get_compiler(connection=postgres))
    assert str(native_error.value) == str(django_error.value)


@pytest.mark.parametrize("method", ["select_format", "_resolve_output_field"])
def test_custom_projection_hooks_are_declined_without_invoking_them(postgres, monkeypatch, method):
    qs = Item.objects.annotate(result=fn.Lower("label")).values("result").order_by()
    check(postgres, qs)

    def custom_hook(*args):
        raise AssertionError("Custom projection hooks must stay in Django")

    monkeypatch.setattr(fn.Lower, method, custom_hook)
    assert compile_statement(qs.query.clone().get_compiler(connection=postgres)) is None
    check(postgres, Item.objects.annotate(result=fn.Upper("label")).values("result").order_by())


def test_field_format_guard_only_applies_to_selected_types(postgres, monkeypatch):
    base = Item.objects.filter(label="x").order_by()
    for qs in (base, base.values("label"), base.annotate(text=Value("x", models.TextField())).values("text")):
        check(postgres, qs)

    def custom_formatter(*args):
        raise AssertionError("Field formatting belongs on Django's worker")

    monkeypatch.setattr(models.TextField, "select_format", custom_formatter)
    for qs in (base, base.values("label"), base.annotate(text=Value("x", models.TextField())).values("text")):
        assert compile_statement(qs.query.clone().get_compiler(connection=postgres)) is None
    check(postgres, base.values("rank"))
    check(postgres, base.defer("label"))


@pytest.mark.parametrize(
    ("field", "literal"),
    [
        ("day", date(2024, 2, 29)),
        ("start", time(11, 12, 13, 456789)),
        ("stamp", datetime(2024, 2, 29, 11, 12, 13, 456789, tzinfo=UTC)),
    ],
)
def test_temporal_subtraction_duration_bindings(postgres, field, literal):
    postgres.settings_dict["TIME_ZONE"] = None
    correlated = Event.objects.filter(pk=models.OuterRef("pk")).values(field)
    difference = F(field) - Value(literal)
    other = models.Case(models.When(pk=2, then=F(field)), default=Value(literal)) - F(field)
    null = F(field) - Value(None, output_field=Event._meta.get_field(field))
    subquery = models.Subquery(correlated) - F(field)
    for expr in (difference, other, null, subquery):
        qs = Event.objects.annotate(span=expr).filter(span__gt=timedelta(microseconds=1)).values("span")
        check(postgres, qs)


def test_temporal_subtraction_in_aggregate_default(postgres):
    metric = models.Sum(F("stamp") - F("stamp"), default=fn.Now() - fn.Now())
    check(postgres, Event.objects.values("owner_id").annotate(duration=metric))


def test_temporal_subtraction_honors_operation_overrides(postgres, monkeypatch):
    qs = Event.objects.annotate(duration=F("stamp") - F("stamp")).values("duration")
    check(postgres, qs)
    monkeypatch.setattr(postgres.features, "supports_temporal_subtraction", False)
    with pytest.raises(NotSupportedError) as django_error:
        qs.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(NotSupportedError) as native_error:
        compile_statement(qs.query.clone().get_compiler(connection=postgres))
    assert str(native_error.value) == str(django_error.value)
    dates = Event.objects.annotate(duration=F("day") - F("day")).values("duration")
    check(postgres, dates)
    monkeypatch.setattr(postgres.ops, "subtract_temporals", lambda *_args: ("NULL", ()))
    assert compile_statement(dates.query.clone().get_compiler(connection=postgres)) is None


def check_error(postgres, query, error):
    with pytest.raises(error) as django_error:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(error) as native_error:
        compile_statement(query.clone().get_compiler(connection=postgres))
    assert str(native_error.value) == str(django_error.value)
    assert postgres.connection is None


@pytest.mark.parametrize("field", ["owner", "pk"])
def test_unbound_outer_reference_is_invalid(postgres, field):
    query = Event.objects.filter(**{field: models.OuterRef("pk")}).query.exists()
    check_error(postgres, query, ValueError)


@pytest.mark.parametrize("supports_default", [True, False])
def test_database_default_in_update(postgres, supports_default):
    postgres.features.supports_default_keyword_in_insert = supports_default
    query = Record.objects.filter(code="abc").query.chain(UpdateQuery)
    query.add_update_values({"count": DatabaseDefault(Value(5))})
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(query.clone().get_compiler(connection=postgres))
    assert actual == expected
    assert [type(value) for value in actual[1]] == [type(value) for value in expected[1]]


@pytest.mark.parametrize("expression", [models.Window(fn.RowNumber(), frame=WindowFrame()), models.Expression()])
def test_abstract_expressions_report_their_django_errors(postgres, expression):
    check_error(postgres, Item.objects.annotate(result=expression).values("result").query, NotImplementedError)


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 introduced AnyValue.")
def test_any_value_requires_postgres_16(postgres):
    postgres.pg_version = 150000
    query = Item.objects.annotate(result=models.AnyValue("size")).values("result").query
    check_error(postgres, query, NotSupportedError)


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1 added the UUID functions.")
@pytest.mark.parametrize("feature", ["uuid4", "uuid7", "uuid7_shift"])
def test_uuid_function_feature_errors(postgres, feature):
    if feature == "uuid4":
        postgres.features.supports_uuid4_function = False
        expr = fn.UUID4()
    elif feature == "uuid7":
        postgres.pg_version = 170000
        expr = fn.UUID7()
    else:
        postgres.features.supports_uuid7_function_shift = False
        expr = fn.UUID7(timedelta(seconds=1))
    query = Item.objects.annotate(result=expr).values("result").query
    check_error(postgres, query, NotSupportedError)


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1 added standard bitwise aggregates.")
@pytest.mark.parametrize("name", ["BitAnd", "BitOr", "BitXor"])
@pytest.mark.parametrize("has_default", [True, False])
def test_bit_aggregate_feature_errors(postgres, name, has_default):
    postgres.features.supports_bit_aggregations = has_default
    postgres.features.supports_default_in_bit_aggregations = False
    expr = getattr(models, name)("rank", default=0 if has_default else None)
    query = Item.objects.annotate(result=expr).values("result").query
    check_error(postgres, query, NotSupportedError)


@pytest.mark.parametrize(
    "expr",
    [
        models.Func("rank", function="pg_catalog.abs"),
        fn.Upper("label", function="LOWER"),
        fn.StrIndex("label", Value("x"), function="INSTR"),
        fn.Now(function="CURRENT_TIMESTAMP"),
        models.Aggregate(F("size") + 1, function="SUM", filter=Q(rank__gte=2)),
        models.Max("size", function="MIN", filter=Q(label__contains="x")),
    ],
)
def test_standard_function_name_overrides(postgres, expr):
    check(postgres, Item.objects.values("live").annotate(metric=expr).order_by())


@pytest.mark.parametrize("name", ["foo(%s)", "invalid name", "schema..name", "fn; select 1"])
def test_function_name_must_be_an_identifier(postgres, name):
    expr = fn.Upper("label", function=name)
    query = Item.objects.annotate(metric=expr).values("metric").query
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    "aggregate",
    [
        models.Max("rank", filter=Q(size__gt=2)),
        models.Min("rank", filter=Q(size__in=[])),
        models.Sum("rank", filter=~Q(size__in=[])),
        models.Count(F("size") + 2, filter=Q(rank=4)),
        pg.ArrayAgg("rank", order_by="-rank", filter=Q(size=2)),
        pg.ArrayAgg(F("rank") + 8, order_by=F("rank") + 4, filter=Q(size=2)),
        pg.JSONBAgg(F("rank") + 8, order_by=F("rank") + 4, filter=Q(size__in=[])),
    ],
)
def test_aggregate_with_filter_clause_disabled(postgres, aggregate):
    postgres.features.supports_aggregate_filter_clause = False
    check(postgres, Item.objects.values("live").annotate(metric=aggregate).order_by())


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Standard aggregate ordering arrived in Django 6.")
def test_aggregate_ordering_and_multi_argument_distinct_feature_errors(postgres):
    postgres.features.supports_aggregate_order_by_clause = False
    ordered = models.StringAgg("label", Value(","), order_by="-size")
    query = Item.objects.values("live").annotate(labels=ordered).order_by().query
    check_error(postgres, query, NotSupportedError)
    postgres.features.supports_aggregate_distinct_multiple_argument = False
    distinct = models.StringAgg("label", Value(","), distinct=True)
    query = Item.objects.values("live").annotate(labels=distinct).order_by().query
    check_error(postgres, query, NotSupportedError)


@pytest.mark.parametrize(
    "expr",
    [
        models.Func("rank", template="ABS(%(expressions)s)"),
        models.Func("label", function="UPPER", template="%(function)s(%(field)s)"),
        models.Func("size", template="(%(field)s %% %(divisor)d)", divisor=4),
        models.Func(
            Value("猫%%"), F("label"), arg_joiner=" || ", template="(%(expressions)s)", output_field=models.TextField()
        ),
        models.Func(Value("a"), Value("b"), arg_joiner=", ", function="CONCAT"),
        models.Func("size", Value(2), template="greatest(%(expressions)s) + least(%(expressions)s)"),
        models.Func("label", template="COALESCE(%(expressions)s, '%(fallback)s')", fallback="é"),
    ],
)
def test_literal_function_templates_keep_django_bindings(postgres, expr):
    check(postgres, Item.objects.annotate(value=expr).values("value").order_by("value"))


def test_template_errors_are_preserved_without_running_application_formatters(postgres):
    invalid = models.Func("rank", template="ABS(%(missing)s)")
    query = Item.objects.annotate(value=invalid).values("value").query
    with pytest.raises(KeyError, match="missing"):
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(KeyError, match="missing"):
        compile_statement(query.clone().get_compiler(connection=postgres))

    class Marker:
        def __str__(self):
            raise AssertionError("formatted application value on the loop")

    unsafe = models.Func("rank", template="%(field)s + %(marker)s", marker=Marker())
    query = Item.objects.annotate(value=unsafe).values("value").query
    assert compile_statement(query.get_compiler(connection=postgres)) is None
