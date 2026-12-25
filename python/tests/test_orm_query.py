"""Compare native SELECT plans with Django's PostgreSQL compiler."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import django
import pytest
from django.db import models
from django.db.models import Q
from psycopg.types.numeric import Int2, Int4, Int8

from django_bolt import _core

ADAPTERS = (Int2, Int4, Int8)
COLUMNS = (
    ("uid", "uid", "item key", "auto", False),
    ("title", "title", "item", "text", True),
    ("size", "size", "size", "int4", False),
    ("live", "live", "live", "bool", True),
)


def root():
    return _core._orm_query("inventory", COLUMNS, 0, ("-size",), django.VERSION[:2])


def test_native_plans_persist_and_keep_data_out_of_sql():
    base = root().filter(Q, (), {"pk__gte": 3}, False)
    text = "x' OR 1=1 --"
    left = base.filter(Q, (), {"title": text}, False).order_by(("pk",)).project(("title", "pk"))
    right = base.filter(Q, (), {"live": False}, True)
    assert left.slice(2, 5).compile("all", ADAPTERS) == (
        'SELECT "inventory"."item" AS "title", "inventory"."item key" AS "pk" FROM "inventory" '
        'WHERE ("inventory"."item key" >= %s AND "inventory"."item" = %s) ORDER BY 2 ASC LIMIT 3 OFFSET 2',
        (3, text),
    )
    assert right.compile("count", ADAPTERS) == (
        'SELECT COUNT(*) AS "__count" FROM "inventory" WHERE ("inventory"."item key" >= %s '
        'AND NOT (NOT "inventory"."live" AND "inventory"."live" IS NOT NULL))',
        (3,),
    )
    assert base.compile("exists", ADAPTERS) == (
        'SELECT %s AS "a" FROM "inventory" WHERE "inventory"."item key" >= %s LIMIT 1',
        (1, 3),
    )
    assert base.compile("all", ADAPTERS)[0].endswith('ORDER BY "inventory"."size" DESC')
    assert root().compile("all", ADAPTERS)[1] == ()


def test_plan_owns_mutable_inputs_and_replays_in_order():
    keys = [4, 1, 4]
    expr = Q(pk__in=keys) | ~Q(title=None)
    plan = root().filter(Q, (expr,), {"size": 3}, True).order_by(("title",)).project(("pk",)).slice(1, 3)
    keys.clear()
    expr.children.clear()
    sql, params = plan.compile("all", ADAPTERS)
    assert " IN (%s, %s)" in sql
    assert params == (4, 1, 3)
    assert type(params[-1]) is Int4
    steps = plan.steps(Q)
    assert steps == [
        ("exclude", (Q(pk__in=[4, 1, 4]) | ~Q(title=None),), {"size": 3}),
        ("order_by", ("title",), {}),
        ("values", ("pk",), {}),
        ("slice", (1, 3), {}),
    ]
    steps[0][1][0].children.clear()
    assert plan.steps(Q)[0][1][0].children


def test_ineligible_query_never_interprets_an_expression_or_calls_user_code():
    class ApplicationValue:
        def __str__(self):
            raise AssertionError

        def __int__(self):
            raise AssertionError

        def __iter__(self):
            raise AssertionError

    class Identifier(str):
        def __str__(self):
            raise AssertionError

    for field, value in (
        ("pk", ApplicationValue()),
        ("size__in", ApplicationValue()),
        ("title", models.F("size")),
        ("pk__in", iter([3, 4])),
        ('title" OR', "oops"),
        ("title", Identifier("x")),
    ):
        assert root().filter(Q, (), {field: value}, False) is None
    for name in (Identifier("uid"), "title__len", "?", 'uid"; DROP TABLE "foo', object()):
        assert root().order_by((name,)) is None
        assert root().project((name,)) is None
    sliced = root().slice(0, 4)
    assert sliced.filter(Q, (), {"size": 1}, False) is None
    assert sliced.order_by(("title",)) is None


@pytest.mark.parametrize("invalid", ["", 'a"b', "a%b", "a\x00b"])
def test_reject_invalid_identifiers(invalid):
    assert _core._orm_query(invalid, COLUMNS, 0, (), django.VERSION[:2]) is None


def test_query_features_follow_django_release_and_decline_unknown_versions():
    for version in ((5, 2), (6, 0), (6, 1)):
        base = _core._orm_query("inventory", COLUMNS, 0, (), version)
        plan = base.filter(Q, (), {"title__in": [None, "abc"]}, True)
        sql, params = plan.compile("all", ADAPTERS)
        assert params == ("abc",)
        cleared = base.order_by(()).compile("first", ADAPTERS)[0]
        if version >= (6, 1):
            assert sql.endswith('NOT (("inventory"."item" IN (%s) OR "inventory"."item" IS NULL))')
            assert "ORDER BY" not in cleared
        else:
            assert sql.endswith('NOT ("inventory"."item" IN (%s) AND "inventory"."item" IS NOT NULL)')
            assert cleared.endswith('ORDER BY "inventory"."item key" ASC LIMIT 1')
    assert _core._orm_query("inventory", COLUMNS, 0, (), (9, 9)) is None


def test_latest_filter_checks_only_its_own_lookups():
    plan = root().filter(Q, (), {"size__gte": 7}, False)
    plan = plan.filter(Q, (), {"title": "ABC"}, False)
    assert plan.lookups() == ((2, "gte"), (1, "exact"))
    assert plan.lookups(True) == ((1, "exact"),)


def summarize(plan, columns):
    inputs = tuple(
        (alias, function, None if name == "*" else ("F", name), distinct, None, None)
        for alias, function, name, distinct in columns
    )
    if (summary := plan.summary(Q, inputs)) is None:
        return None
    return *plan.compile_summary(summary, ADAPTERS), summary


def test_summary_compiles_typed_columns_and_reuses_the_filtered_plan():
    plan = root().filter(Q, (), {"size__gte": 0}, False).order_by(("pk",))
    columns = (
        ("n", "COUNT", "*", False),
        ("titles", "COUNT", "title", True),
        ("mean", "AVG", "size", False),
        ("size__sum", "SUM", "size", False),
        ("first", "MIN", "title", False),
        ("last", "MAX", "pk", False),
    )
    sql, params, summary = summarize(plan, columns)
    assert sql == (
        'SELECT COUNT(*) AS "n", COUNT(DISTINCT "inventory"."item") AS "titles", '
        'AVG("inventory"."size") AS "mean", SUM("inventory"."size") AS "size__sum", '
        'MIN("inventory"."item") AS "first", MAX("inventory"."item key") AS "last" '
        'FROM "inventory" WHERE "inventory"."size" >= %s'
    )
    assert params == (0,) and type(params[0]) is Int4
    assert summary.result((2, 1, Decimal("4.5"), 9, "a", 2)) == {
        "n": 2,
        "titles": 1,
        "mean": 4.5,
        "size__sum": 9,
        "first": "a",
        "last": 2,
    }
    assert type(summary.result((1, 0, Decimal("1"), 1, None, 1))["mean"]) is float
    assert plan.compile("all", ADAPTERS)[0].endswith('ORDER BY "inventory"."item key" ASC')
    projected = plan.project(("pk",))
    assert summarize(projected, columns)[:2] == (sql, params)
    assert projected.compile("all", ADAPTERS) == (
        'SELECT "inventory"."item key" AS "pk" FROM "inventory" WHERE "inventory"."size" >= %s ORDER BY 1 ASC',
        params,
    )
    empty = plan.filter(Q, (), {"pk__in": []}, False)
    sql, params, aggregate = summarize(empty, columns)
    assert (sql, params) == ("", ())
    assert list(aggregate.result(None).values()) == [0, 0, None, None, None, None]
    outer = (
        'SELECT COUNT(*), COUNT(DISTINCT "__col1"), AVG("__col2"), SUM("__col2"), MIN("__col1"), MAX("__col3") FROM '
    )
    inner = (
        '"inventory"."item" AS "__col1", "inventory"."size" AS "__col2", "inventory"."item key" AS "__col3" '
        'FROM "inventory" WHERE "inventory"."size" >= %s ORDER BY '
    )
    sql, params, _ = summarize(plan.slice(1, 4), columns)
    assert sql == f'{outer}(SELECT {inner}"inventory"."item key" ASC LIMIT 3 OFFSET 1) subquery'
    assert params == (0,) and type(params[0]) is Int4
    sql = summarize(projected.slice(1, 4), columns)[0]
    assert sql == f'{outer}(SELECT "inventory"."item key" AS "pk", {inner}1 ASC LIMIT 3 OFFSET 1) subquery'
    assert summarize(plan.distinct(("title",)), columns) is None


def test_sum_of_bigint_retains_unbounded_integer_precision():
    plan = _core._orm_query("stock", (("qty", "qty", "qty", "int8", False),), 0, (), django.VERSION[:2])
    _, _, summary = summarize(plan, (("total", "SUM", "qty", False),))
    total = 2**80 + 1
    result = summary.result((Decimal(total),))
    assert result == {"total": total} and type(result["total"]) is int


@pytest.mark.parametrize(
    "columns",
    [
        (),
        (("label", "SUM", "title", False),),
        (("n", "COUNT", "*", True),),
        (("n", "MIN", "*", False),),
        (("n", "UNSUPPORTED", "title", False),),
        (("n", "MAX", "unknown", False),),
        (("n", "MAX", "live", False),),
        (("bad%alias", "MAX", "pk", False),),
        (('bad"alias', "MAX", "pk", False),),
        (("bad alias", "MAX", "pk", False),),
        (("total", "SUM", "pk", False), ("total", "SUM", "pk", False)),
        (("size", "SUM", "pk", False), ("n", "AVG", "size", False)),
    ],
)
def test_summary_defers_unresolved_aggregates_to_django(columns):
    assert summarize(root(), columns) is None


def test_sum_of_big_auto_keeps_postgres_numeric():
    plan = _core._orm_query("stock", (("id", "id", "id", "bigauto", False),), 0, (), django.VERSION[:2])
    _, _, summary = summarize(plan, (("total", "SUM", "pk", False),))
    total = Decimal(2**80 + 1)
    assert summary.result((total,))["total"] is total


@pytest.mark.parametrize(
    ("kind", "average"),
    [
        ("decimal", Decimal("1000000000000000000.123456789")),
        ("time", timedelta(hours=12, microseconds=1)),
        ("duration", timedelta(days=-1, microseconds=1)),
    ],
)
def test_aggregate_preserves_postgres_numeric_and_interval_types(kind, average):
    columns = (*COLUMNS, ("cost", "cost", "cost", kind, True))
    plan = _core._orm_query("stock", columns, 0, (), django.VERSION[:2])
    _, _, summary = summarize(plan, (("mean", "AVG", "cost", False),))
    assert summary.result((average,))["mean"] is average
    assert summary.result(None) == {"mean": None}
