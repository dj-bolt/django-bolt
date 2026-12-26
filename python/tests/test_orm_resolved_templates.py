"""Django's literal Func and Aggregate options keep their SQL and parameter order."""

from __future__ import annotations

import django
import pytest
from django.contrib.postgres import aggregates as pg
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q, Value
from django.db.models import functions as fn

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def check(postgres, expression):
    query = Item.objects.values("live").annotate(metric=expression).order_by().query
    stock = query.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    compiler = query.get_compiler(connection=postgres)
    actual = compile_statement(compiler)
    assert actual == expected
    assert [type(p) for p in actual[1]] == [type(p) for p in expected[1]]
    assert compiler.annotation_col_map == stock.annotation_col_map
    assert postgres.connection is None


@pytest.mark.parametrize(
    "expression",
    [
        fn.Lower("label", template="LOWER(TRIM(%(expressions)s))"),
        fn.Lower("label", function="UPPER", template='%(function)s(%(field)s) COLLATE "%(locale)s"', locale="C"),
        fn.Length("label", template="%(function)s(TRIM(%(expressions)s))"),
        fn.Now(template="CURRENT_TIMESTAMP"),
        fn.Now(function="CURRENT_DATE", template="%(function)s", arg_joiner=" ", extra_context="unused"),
        fn.Coalesce("size", Value(0), template="ABS(%(function)s(%(expressions)s))"),
        fn.Concat("label", Value("/"), "label", arg_joiner=" || ", output_field=models.TextField()),
        models.Func(Value("TAG"), function="LOWER", extra_context="unused"),
        models.Func(Value(2), function=None, template="ABS(%(expressions)s)"),
        models.Func("size", Value(2), function="ABS", arg_joiner=" + "),
        models.Aggregate(
            "size",
            template="PERCENTILE_CONT(%(quantile).2f) WITHIN GROUP (ORDER BY %(field)s)",
            quantile=0.5,
            output_field=models.FloatField(),
        ),
        models.Aggregate(
            "size",
            function="PERCENTILE_CONT",
            template="%(function)s(0.5) WITHIN GROUP (ORDER BY %(expressions)s)",
            output_field=models.FloatField(),
        ),
        models.Sum("rank", template="ABS(%(function)s(%(expressions)s))"),
        models.Avg("size", template="ROUND(%(function)s(%(expressions)s), %(precision)d)", precision=2),
        models.Count("label", distinct=True, template="%(function)s(%(distinct)s%(expressions)s)"),
        models.StdDev("rank", sample=True, template="ABS(%(function)s(%(expressions)s))"),
        models.Variance("rank", sample=False, template="ABS(%(function)s(%(expressions)s))"),
    ],
)
def test_stock_expression_templates(postgres, expression):
    check(postgres, expression)


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("feature", [False, True])
def test_distinct_filter_and_default_use_djangos_versioned_template(postgres, filtered, feature):
    postgres.features.supports_aggregate_filter_clause = feature
    template = "ABS(%(function)s(%(distinct)s%(expressions)s)"
    if django.VERSION >= (6, 0):
        template += "%(filter)s"
    check(
        postgres,
        models.Sum(
            F("size") + 3,
            distinct=True,
            filter=Q(rank__gte=7) if filtered else None,
            template=template + ")",
            default=4,
        ),
    )


@pytest.mark.parametrize("filtered", [False, True])
def test_ordered_aggregate_preserves_source_then_order_then_filter_bindings(postgres, filtered):
    if django.VERSION >= (6, 0):
        template = "CARDINALITY(%(function)s(%(expressions)s%(order_by)s)%(filter)s)"
    else:
        # With FILTER, 5.2 overrides the constructor's template using its
        # class-level aggregate template before applying filter_template.
        template = "CARDINALITY(%(function)s(%(expressions)s %(order_by)s))"
    check(
        postgres,
        pg.ArrayAgg(
            F("rank") + 11,
            order_by=(F("size") + 13).desc(nulls_last=True),
            filter=Q(rank__gte=17) if filtered else None,
            template=template,
        ),
    )


@pytest.mark.parametrize("name", ['"pg_catalog"."lower"', 'pg_catalog."lower"', '"my.schema"."my""func"', '"α β".f'])
def test_quoted_function_names(postgres, name):
    check(postgres, models.Func("label", function=name))
    check(postgres, fn.Lower("label", function=name, template="%(function)s(%(field)s)"))


@pytest.mark.parametrize(
    "name",
    ['""', '"missing', 'foo."bar"trailing', '"foo".', "foo..bar", '"foo"; SELECT 1', '"nul\0byte"', '"back\\"slash"'],
)
def test_invalid_function_components_are_declined(postgres, name):
    for options in ({}, {"template": "%(function)s(%(field)s)"}):
        expr = models.Func("label", function=name, **options)
        query = Item.objects.annotate(a=expr).query
        assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_preflight_does_not_run_formatters_or_projection_hooks(postgres):
    called = []

    class Literal(str):
        def __str__(self):
            called.append("format")
            return "C"

    class Application(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            called.append("projection")
            return "LOWER(%s)", ("X",)

    unsafe = fn.Lower("label", template='%(function)s(%(field)s) COLLATE "%(locale)s"', locale=Literal("C"))
    compiler = Item.objects.annotate(a=unsafe).query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    selected = Item.objects.annotate(a=Application("label"), b=fn.Length("label", template="LENGTH(%(field)s)"))
    assert compile_statement(selected.query.get_compiler(connection=postgres), extensions=True) is None
    assert called == []
