"""Compare native aggregates with the synchronous ORM on the same PostgreSQL rows."""

from __future__ import annotations

from datetime import time, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import FieldError
from django.db import connections, models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value
from django.db.models.sql.subqueries import AggregateQuery

from django_bolt import BoltAPI, _orm_native, async_orm
from tests.test_models import BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


class Sample(models.Model):
    id = models.BigAutoField(primary_key=True)
    score = models.IntegerField(null=True, db_column="raw score")
    label = models.TextField()
    units = models.BigIntegerField(default=1 << 62)

    class Meta:
        app_label = "native_aggregates"
        db_table = "sample"


@pytest.fixture
def samples(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Sample)
    Sample.objects.using(pg.ALIAS).bulk_create(
        [
            Sample(score=2, label="red"),
            Sample(score=2, label="red"),
            Sample(score=7, label="blue"),
            Sample(score=None, label="rose"),
            Sample(score=99, label="skip"),
        ]
    )


def selected():
    return (
        Sample.objects.using(pg.ALIAS)
        .filter(Q(label__startswith="r") | (Q(score__gt=5) & ~Q(label="skip")))
        .order_by("-score", "pk")
    )


def expressions():
    args = (Sum("score"), Avg("score"), Count("label"))
    kwargs = {
        "rows": Count("*"),
        "scored": Count("score"),
        "lowest": Min("score"),
        "highest": Max("score"),
        "first": Min("label"),
        "last": Max("label"),
        "labels": Count("label", distinct=True),
        "total": Sum("score", distinct=True),
        "mean": Avg("score", distinct=True),
        # PostgreSQL returns numeric for both. Django converts only the second sum to int.
        "keys": Sum("pk"),
        "units_total": Sum("units"),
    }
    return args, kwargs


def typed(result):
    return [(key, type(value), value) for key, value in result.items()]


def test_count_honors_a_converter_installed_during_fetch(on_loop, samples, monkeypatch):
    fetch = async_orm._Pool.fetch
    seen = []

    def convert(value, expression, connection):
        assert type(expression) is Count and expression.is_summary
        assert connection.alias == pg.ALIAS
        seen.append(value)
        return value + 10

    async def install_converter(pool, wrapper, sql, params):
        rows = await fetch(pool, wrapper, sql, params)
        assert "COUNT(*)" in sql
        monkeypatch.setattr(Count.output_field, "from_db_value", convert, raising=False)
        return rows

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            n = await Sample.objects.using(pg.ALIAS).acount()
        assert n == 15
        assert seen == [5]
        assert not calls, calls
        return {"ok": True}

    monkeypatch.setattr(async_orm._Pool, "fetch", install_converter)
    check(api)


def test_outer_compiler_can_filter_the_inner_queryset(on_loop, samples, monkeypatch):
    source = Sample.objects.using(pg.ALIAS)
    distinct = source.values("score").distinct()
    assert distinct.count() == 4
    calls = []
    original = AggregateQuery.get_compiler

    def only_high_scores(self, *args, **kwargs):
        if self.model is Sample:
            calls.append(self.inner_query.model)
            self.inner_query.add_q(Q(score__gt=5))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(AggregateQuery, "get_compiler", only_high_scores)
    assert distinct.count() == 2
    assert distinct.aggregate(n=Count("score")) == {"n": 2}
    calls.clear()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await distinct.acount() == 2
        assert await distinct.aaggregate(n=Count("score")) == {"n": 2}
        rows = Sample.objects.using(pg.ALIAS)
        assert await rows.order_by("pk")[:3].acount() == 2
        assert await rows.values("score").annotate(n=Count("pk")).acount() == 2
        assert await rows.acount() == 5
        assert calls == [Sample] * 4
        return {"ok": True}

    check(api)


def test_native_aggregates_preserve_alias_order_types_and_sql(on_loop, samples, loop_selects):
    args, kwargs = expressions()
    expected = typed(selected().aggregate(*args, **kwargs))
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            args, kwargs = expressions()
            result = await selected().aaggregate(*args, **kwargs)
        assert typed(result) == expected
        assert loop_selects == [(pg.ALIAS, sql.encode())]
        assert not calls, calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("projection", ["values", "flat", "all_fields"])
def test_native_aggregate_replaces_local_projection(on_loop, samples, loop_selects, projection):
    def projected():
        rows = selected()
        if projection == "flat":
            return rows.values_list("label", flat=True)
        if projection == "all_fields":
            return rows.values()
        return rows.values("label")

    expected_rows = list(projected())
    expected = typed(projected().aggregate(total=Sum("score"), rows=Count("*")))
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            qs = projected()
            result = await qs.aaggregate(total=Sum("score"), rows=Count("*"))
        assert typed(result) == expected
        assert loop_selects == [(pg.ALIAS, sql.encode())]
        assert not calls, calls
        # A summary must not replace the projection on the original QuerySet.
        assert [row async for row in qs] == expected_rows
        return {"ok": True}

    check(api)


def test_native_aggregates_distinguish_empty_in_from_an_empty_result(on_loop, samples, loop_selects):
    args, kwargs = expressions()
    expected = typed(selected().filter(pk__in=[]).aggregate(*args, **kwargs))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            args, kwargs = expressions()
            base = selected()
            assert typed(await base.filter(pk__in=[]).aaggregate(*args, **kwargs)) == expected
            assert not loop_selects
            assert typed(await base.filter(label="missing").aaggregate(*args, **kwargs)) == expected
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS]
        assert not calls, calls
        return {"ok": True}

    check(api)


def fallbacks():
    changed = Sum("score")
    changed.function = "MAX"
    yield selected(), {"changed": changed}
    yield selected(), {"large": Count("score", filter=Q(score__gt=F("pk")))}
    yield selected(), {"rounded": Avg("score", output_field=models.IntegerField())}
    yield selected().filter(label="missing"), {"fallback": Sum("score", default=Value(17))}
    yield selected().order_by("label").distinct("label"), {"total": Sum("score")}
    yield selected()[:3], {"large": Count("score", filter=Q(score__gt=F("pk")))}
    yield selected(), {"score": Sum("score"), "mean": Avg("score")}
    yield selected(), {"invalid alias": Count("*")}
    yield selected(), {"invalid": "score"}


def test_native_aggregates_accept_conditions_slices_and_joined_projections(on_loop, samples):
    def shapes():
        yield selected(), {"large": Count("score", filter=Q(score__gt=2))}
        yield selected().filter(label="missing"), {"fallback": Sum("score", default=17)}
        yield selected().order_by("pk")[1:3], {"total": Sum("score")}
        yield selected().values("label")[:2], {"total": Sum("score")}
        # Two posts have two tags each. Dropping the join would lose two rows.
        yield BlogPost.objects.using(pg.ALIAS).values("tags__name"), {"rows": Count("pk")}

    expected = [typed(rows.aggregate(**kwargs)) for rows, kwargs in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for (rows, kwargs), reference in zip(shapes(), expected, strict=True):
                assert typed(await rows.aaggregate(**kwargs)) == reference
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_unsupported_aggregates_use_django_validation_and_conversion(on_loop, samples):
    expected = []
    for qs, kwargs in fallbacks():
        try:
            expected.append(typed(qs.aggregate(**kwargs)))
        except (TypeError, ValueError, FieldError, NotImplementedError) as error:
            expected.append(error)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (qs, kwargs), reference in zip(fallbacks(), expected, strict=True):
            with django_calls() as calls:
                if isinstance(reference, Exception):
                    with pytest.raises(type(reference)) as caught:
                        await qs.aaggregate(**kwargs)
                    assert str(caught.value) == str(reference)
                else:
                    assert typed(await qs.aaggregate(**kwargs)) == reference
            assert calls["Query.__init__"], kwargs
        return {"ok": True}

    check(api)


class Metric(models.Model):
    amount = models.DecimalField(max_digits=24, decimal_places=4, null=True)
    elapsed = models.DurationField(null=True)
    at = models.TimeField(null=True)

    class Meta:
        app_label = "native_aggregates"
        db_table = "metric"


@pytest.fixture
def metrics(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Metric)
    manager = Metric.objects.db_manager(pg.ALIAS)
    manager.bulk_create(
        [
            Metric(amount=Decimal("9007199254740993.3333"), elapsed=timedelta(days=1, microseconds=3), at=time.max),
            Metric(amount=Decimal("-0.1000"), elapsed=timedelta(microseconds=-1), at=time(microsecond=1)),
            Metric(amount=Decimal("-0.1000"), elapsed=timedelta(microseconds=-1), at=time(microsecond=1)),
            Metric(),
        ]
    )
    return manager


def metric_expressions():
    return (
        Sum("amount"),
        Avg("amount", distinct=True),
        Min("amount"),
        Max("amount"),
        Count("amount"),
        Sum("elapsed", distinct=True),
        Avg("elapsed"),
        Min("elapsed"),
        Max("elapsed"),
        Count("elapsed"),
        # PostgreSQL returns intervals for SUM and AVG, and times for MIN and MAX.
        Sum("at"),
        Avg("at"),
        Min("at"),
        Max("at"),
        Count("at", distinct=True),
    )


def test_native_decimal_duration_and_time_aggregates(on_loop, metrics, loop_selects):
    nulls = typed(metrics.filter(amount__isnull=True).aggregate(*metric_expressions()))
    expected = typed(metrics.order_by("at").aggregate(*metric_expressions()))
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            result = await metrics.order_by("at").aaggregate(*metric_expressions())
            assert typed(result) == expected
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert typed(await metrics.filter(amount__isnull=True).aaggregate(*metric_expressions())) == nulls
            assert typed(await metrics.filter(pk__in=[]).aaggregate(*metric_expressions())) == nulls
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 2
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_resolved_groups_infer_the_output_of_each_column(on_loop, metrics):
    """Django caches a field and a converter on each resolved aggregate. Bolt must find the same class again."""
    groups = metrics.annotate(double=F("id") * 2, half=F("id") / 2.0).order_by("id").values("id", "double", "half")
    groups = groups.annotate(*metric_expressions(), units=Avg("id"), most=Max("double"), rate=Avg("half"))
    expected = [typed(row) for row in groups]
    assert groups.count() == 4
    api = BoltAPI()

    @api.get("/read")
    async def read():
        await metrics.acount()
        # The first read fills the caches. The second read checks them.
        for _ in range(2):
            assert _orm_native.compile_select(groups.all(), connections[pg.ALIAS], "all") is not None
            assert [typed(row) async for row in groups.all()] == expected
        sample = groups.query.annotations["amount__avg"]
        good = vars(sample)["output_field"]
        for wrong in (models.FloatField(), models.IntegerField(), type("Money", (models.DecimalField,), {})()):
            sample.output_field = wrong
            assert _orm_native.compile_select(groups.all(), connections[pg.ALIAS], "all") is None
        sample.output_field = good
        assert _orm_native.compile_select(groups.all(), connections[pg.ALIAS], "all") is not None
        return {"ok": True}

    check(api)


def test_metric_aggregates_with_custom_output_and_defaults_use_django(on_loop, metrics):
    def cases():
        yield metrics.all(), Avg("amount", output_field=models.FloatField())
        yield metrics.filter(elapsed__isnull=True), Sum("elapsed", default=timedelta(seconds=2))
        yield metrics.filter(at__isnull=True), Min("at", default=time(8, 15))

    expected = [typed(qs.aggregate(value=expr)) for qs, expr in cases()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (qs, expr), reference in zip(cases(), expected, strict=True):
            with django_calls() as calls:
                assert typed(await qs.aaggregate(value=expr)) == reference
            assert calls["Query.__init__"], expr
        return {"ok": True}

    check(api)


def test_native_filters_preserve_decimal_precision_and_bind_intervals(on_loop, metrics):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(Metric) as calls:
            totals = await metrics.filter(
                amount__in=[Decimal("-0.1"), Decimal("-0.10000"), 0, None],
                elapsed=timedelta(microseconds=-1),
                at__range=(time.min, time.max),
            ).aaggregate(value=Sum("amount"), n=Count("*"))
            assert totals == {"value": Decimal("-0.2000"), "n": 2}
            assert type(totals["value"]) is Decimal
        assert not calls, calls
        return {"ok": True}

    check(api)
