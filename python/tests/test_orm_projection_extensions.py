"""Worker-owned projection hooks with Rust SELECT layout and grouping."""

from __future__ import annotations

import asyncio

import pytest
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db import connections, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import functions as fn
from django.db.models.sql.subqueries import AggregateQuery
from django.test.utils import register_lookup

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_models import BlogPost
from .test_orm_differential import Item
from .test_orm_temporal import Event


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    connection = DatabaseWrapper({"OPTIONS": {}, "TIME_ZONE": None})
    connection.pg_version = 180000
    return connection


def compare(postgres, qs, events):
    stock = qs.query.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    observed = events.copy()
    events.clear()
    native = qs.query.clone().get_compiler(connection=postgres)
    assert compile_statement(native) is None
    assert not events
    assert compile_statement(native, extensions=True) == expected
    assert events == observed
    assert native.select == stock.select
    assert native.klass_info == stock.klass_info
    assert native.annotation_col_map == stock.annotation_col_map
    assert native.col_count == stock.col_count
    assert postgres.connection is None


@pytest.mark.parametrize("grouped", [False, True])
def test_projection_format_arguments_and_order(postgres, grouped):
    events = []

    class Score(models.Func):
        output_field = models.IntegerField()

        def as_sql(self, compiler, connection):
            raise AssertionError("PostgreSQL hook takes precedence.")

        def as_postgresql(self, compiler, connection):
            assert compiler.connection is connection
            events.append(("sql", compiler.select is None))
            return "%s", [6]

        def select_format(self, compiler, sql, params):
            events.append(("format", compiler.select is None, type(params)))
            return f"({sql} + %s)", [*params, 1]

    annotations = {"score": Score(), "size_max": models.Max("size")} if grouped else {"score": Score()}
    qs = Item.objects.annotate(**annotations).values("live", *annotations).order_by("-score")
    compare(postgres, qs, events)
    assert events[:2] == [("sql", True), ("format", True, list)]


@pytest.mark.parametrize("field", ["day", "start", "stamp"])
def test_nested_custom_temporal_aggregate_default(postgres, field):
    events = []

    class Clock(fn.Now):
        output_field = models.DateTimeField()

        def as_postgresql(self, compiler, connection):
            events.append(compiler.select is None)
            return "%s::timestamp AT TIME ZONE 'UTC'", ["2024-04-09"]

    default = {"day": fn.TruncDate, "start": fn.TruncTime, "stamp": fn.TruncHour}[field](Clock())
    qs = Event.objects.annotate(first=models.Min(field, default=default)).values("first")
    compare(postgres, qs, events)
    assert events[0] and not events[-1]


def test_custom_aggregate_and_nested_scalar(postgres):
    events = []

    class Highest(models.Max):
        def as_sql(self, compiler, connection, **extra):
            events.append("aggregate")
            return super().as_sql(compiler, connection, **extra)

    class Text(models.Func):
        function = "LOWER"

        def as_sql(self, compiler, connection, **extra):
            events.append("scalar")
            return super().as_sql(compiler, connection, **extra)

    qs = Item.objects.values("live").annotate(high=Highest("size"), label2=fn.Upper(Text("label"))).order_by()
    compare(postgres, qs, events)
    assert events[:2] == ["aggregate", "scalar"]


def test_custom_exists_keeps_empty_result_value(postgres):
    class Membership(models.Exists):
        template = models.Subquery.template

    qs = Item.objects.annotate(found=Membership(Item.objects.none())).values("found")
    compare(postgres, qs, [])


@pytest.mark.parametrize("shortcut", [EmptyResultSet, FullResultSet])
def test_application_result_set_shortcuts(postgres, shortcut):
    events = []

    class Predicate(models.Func):
        output_field = models.BooleanField()

        def as_postgresql(self, compiler, connection):
            events.append("sql")
            raise shortcut

    qs = Item.objects.annotate(selected=Predicate()).values("selected")
    compare(postgres, qs, events)
    assert events == ["sql"]


def test_no_application_sql_on_loop_or_before_statement_acceptance(postgres):
    calls = []

    class Failing(models.Func):
        output_field = models.IntegerField()

        def as_postgresql(self, compiler, connection):
            calls.append("sql")
            raise ValueError("application error")

    qs = Item.objects.annotate(score=Failing()).values("score")
    compiler = qs.query.get_compiler(connection=postgres)

    async def attempt():
        return compile_statement(compiler, extensions=True)

    assert asyncio.run(attempt()) is None
    late = qs.annotate(extra=models.Func("size", template="ABS(%(expressions)s)", output_field=models.IntegerField()))
    assert compile_statement(late.query.get_compiler(connection=postgres), extensions=True) is None
    assert compile_statement(qs.union(qs).query.get_compiler(connection=postgres), extensions=True) is None
    assert not calls
    with pytest.raises(ValueError, match="application error"):
        compile_statement(compiler, extensions=True)
    assert calls == ["sql"]


def test_annotation_transform_observes_selected_columns(postgres):
    events = []

    class ModTen(fn.Mod, models.Transform):
        def __init__(self, expr):
            events.append("init")
            super().__init__(expr, 10)

        def as_postgresql(self, compiler, connection, **extra):
            events.append(("sql", compiler.col_count))
            return super().as_postgresql(compiler, connection, **extra)

    field = models.IntegerField()
    field.register_lookup(ModTen, "last_digit")
    qs = (
        Item.objects.values("live")
        .annotate(total=models.Sum("size", output_field=field))
        .order_by("-total__last_digit")
    )
    compare(postgres, qs, events)
    assert events == ["init", ("sql", 2)]


@pytest.mark.parametrize("descending", [True, False])
def test_field_ordering_transform(postgres, descending):
    events = []

    class LastDigit(models.Transform):
        lookup_name = "last_digit"

        def as_sql(self, compiler, connection):
            events.append(compiler.col_count)
            sql, params = compiler.compile(self.lhs)
            return f"MOD({sql}, %s)", (*params, 10)

    with register_lookup(models.IntegerField, LastDigit):
        key = "-size__last_digit" if descending else "size__last_digit"
        compare(postgres, Item.objects.order_by(key).values("label"), events)
    assert events == [1]


def test_set_returning_projection_gets_its_own_compiler_inside_aggregate(postgres):
    events = []

    class Series(models.Func):
        function = "GENERATE_SERIES"
        output_field = models.IntegerField()
        set_returning = True

        def as_postgresql(self, compiler, connection):
            events.append(("series", type(compiler).__name__))
            assert compiler.connection is postgres
            assert "series" in compiler.query.annotation_select
            return super().as_sql(compiler, connection)

    class Total(models.Count):
        def as_postgresql(self, compiler, connection):
            events.append(("count", type(compiler).__name__))
            assert "total" in compiler.query.annotation_select
            return super().as_sql(compiler, connection)

    inner = Item.objects.annotate(series=Series(models.Value(1), models.Value(2))).values("series").order_by().query
    inner.subquery = True
    query = AggregateQuery(Item, inner)
    query.annotations = {"total": Total("*")}
    alias = "projection_summary"
    connections[alias] = postgres
    try:
        stock = query.clone().get_compiler(using=alias)
        expected = stock.as_sql()
        observed = events.copy()
        events.clear()
        native = query.clone().get_compiler(using=alias)
        assert compile_statement(native) is None
        assert compile_statement(native, extensions=True) == expected
        assert events == observed == [("count", "SQLAggregateCompiler"), ("series", "SQLCompiler")]
        assert native.col_count == stock.col_count == 1
    finally:
        del connections[alias]


def test_expression_wrapper_forwards_parameter_container(postgres):
    class ServerClock(fn.Now):
        output_field = models.DateTimeField()

    expr = models.ExpressionWrapper(ServerClock(), output_field=models.DateTimeField())
    compare(postgres, Event.objects.annotate(clock=expr).values("clock"), [])


@pytest.mark.parametrize("mode", ["case", "window", "ordering"])
def test_custom_expression_inside_stock_wrapper(postgres, mode):
    events = []

    class Quantity(models.Func):
        function = "ABS"
        output_field = models.IntegerField()

        def as_sql(self, compiler, connection, **extra):
            events.append("argument")
            return super().as_sql(compiler, connection, **extra)

    class Ranking(fn.RowNumber):
        def as_sql(self, compiler, connection, **extra):
            events.append("window")
            return super().as_sql(compiler, connection, **extra)

    if mode == "case":
        expr = models.Case(models.When(live=True, then=Quantity("size")), default=models.Value(0))
        qs = Item.objects.annotate(score=expr).values("score")
    elif mode == "window":
        expr = models.Window(Ranking(), partition_by=["live"], order_by="size")
        qs = Item.objects.annotate(position=expr).values("position")
    else:
        qs = Item.objects.order_by(Quantity("size").desc(nulls_last=True)).values("label")
    compare(postgres, qs, events)
    assert events == ["window" if mode == "window" else "argument"]


@pytest.mark.parametrize(
    "key",
    [
        "owner__size__digit",
        models.F("size__digit").desc(nulls_last=True),
        models.F("owner__size__digit").asc(nulls_first=True),
        fn.Abs("size__digit").desc(),
    ],
)
def test_late_transform_under_field_paths_and_expressions(postgres, key):
    events = []

    class Digit(models.Transform):
        lookup_name = "digit"

        def as_sql(self, compiler, connection):
            events.append(compiler.col_count)
            sql, params = compiler.compile(self.lhs)
            return f"MOD({sql}, %s)", (*params, 10)

    with register_lookup(models.IntegerField, Digit):
        compare(postgres, Item.objects.order_by(key).values("label"), events)
    assert events == [1]


@pytest.mark.parametrize(
    "change",
    [
        lambda q: q.add_q(models.Q(pk=2)),
        lambda q: q.add_q(models.Q(author__name__icontains="Ada")),
        lambda q: q.clear_where(),
        lambda q: q.set_limits(1, 3),
        lambda q: q.add_ordering("author__name"),
        lambda q: q.add_distinct_fields("title"),
    ],
    ids=["filter", "joined-filter", "clear-filter", "limits", "joined-ordering", "distinct-on"],
)
def test_projection_changes_apply_to_later_clauses(postgres, change):
    events = []

    class Lower(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            events.append("sql")
            change(compiler.query)
            return super().as_sql(compiler, connection)

    qs = BlogPost.objects.filter(published=True).order_by().annotate(lower=Lower("title")).values("lower")
    stock = qs.query.clone().get_compiler(connection=postgres)
    native = qs.query.clone().get_compiler(connection=postgres)
    assert compile_statement(native, extensions=True) == stock.as_sql()
    assert events == ["sql", "sql"]
    assert native.query.alias_refcount == stock.query.alias_refcount
    assert native.query.alias_map == stock.query.alias_map
    assert native.query.where == stock.query.where
    assert native.select == stock.select
    assert not vars(native.query).keys() - vars(stock.query).keys()


def test_projection_error_restores_alias_counts_without_retry(postgres):
    events = []

    class Failing(models.Func):
        function = "LOWER"

        def as_sql(self, compiler, connection):
            events.append("sql")
            compiler.query.add_q(models.Q(author__name="Ada"))
            raise RuntimeError("failed after joining")

    qs = BlogPost.objects.annotate(lower=Failing("title")).values("lower")
    native = qs.query.clone().get_compiler(connection=postgres)
    stock = qs.query.clone().get_compiler(connection=postgres)
    with pytest.raises(RuntimeError, match="failed after joining"):
        stock.as_sql()
    with pytest.raises(RuntimeError, match="failed after joining"):
        compile_statement(native, extensions=True)
    assert events == ["sql", "sql"]
    assert native.query.alias_refcount == stock.query.alias_refcount
    assert native.query.alias_map == stock.query.alias_map
