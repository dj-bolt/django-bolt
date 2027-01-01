"""Unresolved scalar INSERT operands must preserve Django's query and hook semantics."""

from __future__ import annotations

from datetime import date, datetime, time

import django
import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField, IntegerRangeField
from django.contrib.postgres.fields.ranges import RangeBoundary
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector, SearchVectorField
from django.core.exceptions import EmptyResultSet, FieldError, FullResultSet
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Value
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Cast, Coalesce, Now
from django.db.models.sql import InsertQuery, UpdateQuery

from django_bolt import _orm_native, _orm_schema
from django_bolt._orm_resolved import compile_statement


class Source(models.Model):
    number = models.IntegerField()

    class Meta:
        app_label = "insert_operands"


class Target(models.Model):
    number = models.IntegerField(null=True)
    default_number = models.IntegerField(db_default=7)
    flag = models.BooleanField(null=True)
    following = models.GeneratedField(expression=F("number") + 1, output_field=models.IntegerField(), db_persist=True)
    numbers = ArrayField(models.IntegerField(), null=True)
    span = IntegerRangeField(null=True)
    document = SearchVectorField(null=True)
    rank = models.FloatField(null=True)

    class Meta:
        app_label = "insert_operands"


class Automatic(models.Model):
    day = models.DateField(auto_now=True)
    at = models.TimeField(auto_now_add=True)
    stamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "insert_operands"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def insert(postgres, rows):
    query = InsertQuery(Target)
    fields = [Target._meta.get_field(name) for name in rows[0]]
    query.insert_values(fields, [Target(**values) for values in rows])
    compiler = query.get_compiler(connection=postgres)
    compiler.returning_fields = [Target._meta.pk, Target._meta.get_field("following")]
    return compiler


def compare(postgres, rows):
    native = insert(postgres, rows)
    actual = compile_statement(native)
    expected = insert(postgres, rows).as_sql()
    assert actual == expected
    assert repr(actual) == repr(expected)
    assert native.returning_params == ()
    assert postgres.connection is None


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("shape", ["ordered", "aggregate", "union", "negative", "stored"])
def test_scalar_insert_clones_without_evaluating_the_source(postgres, shape, bulk):
    source = Source.objects.filter(number__gt=1)
    if shape == "aggregate":
        source = source.values("number").annotate(total=models.Count("pk")).values("total")
    else:
        if shape == "negative":
            source = source.exclude(pk__in=[])
        source = source.values("number")
        if shape == "union":
            source = source.union(Source.objects.filter(number__lt=0).values("number"))
        source = source.order_by("number")
    source = source[:1]
    original = source.query
    aliases = original.alias_refcount.copy()
    rows = [{"number": original if shape == "stored" else source}]
    if bulk:
        rows.append({"number": 42})
    compare(postgres, rows)
    assert source._query is original
    assert original.alias_refcount == aliases
    assert source._result_cache is None


@pytest.mark.parametrize("shape", ["cast", "coalesce", "case", "wrapper", "empty"])
def test_nested_scalar_queries_are_validated_before_resolution(postgres, shape):
    source = Source.objects.order_by("number").values("number")[:1]
    if shape == "cast":
        operand = Cast(source, models.IntegerField())
    elif shape == "case":
        operand = models.Case(models.When(models.Exists(source), then=source), default=Value(1))
    elif shape == "wrapper":
        operand = models.ExpressionWrapper(source, output_field=models.IntegerField())
    else:
        operand = Coalesce(source.none() if shape == "empty" else source, Value(1), output_field=models.IntegerField())
    compare(postgres, [{"number": operand}])
    assert source._result_cache is None


def test_query_used_as_a_scalar_is_still_unsafe_inside_a_literal(postgres):
    source = Source.objects.values("number")[:1]
    operand = Coalesce(source, Value(source, models.CharField()), output_field=models.IntegerField())
    compiler = insert(postgres, [{"number": operand}])
    assert compile_statement(compiler) is None
    assert source._result_cache is None


@pytest.mark.parametrize("none", [False, True])
def test_empty_scalar_insert_propagates_the_same_exception(postgres, none):
    source = Source.objects.none() if none else Source.objects.filter(pk__in=[])
    rows = [{"number": source.values("number")[:1]}]
    with pytest.raises(EmptyResultSet):
        insert(postgres, rows).as_sql()
    with pytest.raises(EmptyResultSet):
        compile_statement(insert(postgres, rows))
    assert postgres.connection is None


def test_later_field_preparation_can_fail_before_an_empty_scalar_is_rendered(postgres):
    rows = [{"number": Source.objects.none().values("number")[:1], "rank": "invalid"}]
    with pytest.raises(ValueError) as stock:
        insert(postgres, rows).as_sql()
    with pytest.raises(ValueError) as native:
        compile_statement(insert(postgres, rows))
    assert native.value.args == stock.value.args


@pytest.mark.parametrize("negated", [False, True])
def test_empty_condition_in_an_assignment_is_distinct_from_the_outer_filter(postgres, negated):
    expression = models.Q(number__in=[])
    query = Target.objects.filter(pk=1).query.chain(UpdateQuery)
    query.add_update_values({"flag": ~expression if negated else expression})
    query.clear_select_clause()
    error = FullResultSet if negated else EmptyResultSet
    with pytest.raises(error) as stock:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(error) as native:
        compile_statement(query.clone().get_compiler(connection=postgres))
    assert native.value.args == stock.value.args


@pytest.mark.parametrize("hook", ["class", "instance", "getter", "deferred", "pending"])
def test_insert_preflight_does_not_mutate_or_evaluate_a_queryset(postgres, monkeypatch, hook):
    def unexpected(*args, **kwargs):
        raise AssertionError("An unverified QuerySet hook was invoked.")

    source = Source.objects.values("number")[:1]
    if hook == "class":
        monkeypatch.setattr(models.QuerySet, "resolve_expression", unexpected)
    elif hook == "instance":
        monkeypatch.setattr(source, "resolve_expression", unexpected)
    elif hook == "getter":
        monkeypatch.setattr(models.QuerySet, "query", property(unexpected))
    elif hook == "deferred":
        source._deferred_filter = False, (), {"number": 2}
    else:
        schema = _orm_schema.schema_for(Source)
        source._query = _orm_native._Pending(Source, schema, schema.plan)
        monkeypatch.setattr(models.QuerySet, "query", _orm_native._resolve)
    stored = source._query
    deferred = source._deferred_filter
    compiler = insert(postgres, [{"number": source}])
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None
    assert source._query is stored and source._deferred_filter is deferred
    assert source._result_cache is None


@pytest.mark.parametrize("bulk", [False, True])
def test_postgres_insert_operands_keep_their_source_expressions(postgres, bulk):
    selected = Source.objects.order_by("number").values("number")
    document = SearchVector(Value("one")) + SearchVector(Value("two"))
    rows = [
        {
            "numbers": ArraySubquery(selected),
            "span": models.Func(
                Value(1), Value(4), RangeBoundary(), function="INT4RANGE", output_field=IntegerRangeField()
            ),
            "document": document,
            "rank": SearchRank(document, SearchQuery("one") | SearchQuery("two")),
        }
    ]
    if bulk:
        rows.append({"numbers": [1, 2], "span": (1, 4), "document": None, "rank": 1.0})
    compare(postgres, rows)


@pytest.mark.parametrize("instance", [False, True])
def test_array_subquery_does_not_invoke_an_overridden_source_accessor(postgres, monkeypatch, instance):
    def unexpected(*args, **kwargs):
        raise AssertionError("An application accessor was invoked.")

    expression = ArraySubquery(Source.objects.values("number"))
    monkeypatch.setattr(expression if instance else ArraySubquery, "get_source_expressions", unexpected)
    compiler = insert(postgres, [{"numbers": expression}])
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize("count", [1, 2])
def test_automatic_fields_discard_supplied_expressions_in_pre_save(postgres, count):
    fields = [Automatic._meta.get_field(name) for name in ("day", "at", "stamp")]

    def statement(native):
        objects = [Automatic(day=F("does_not_exist"), at=Value(None), stamp=Now()) for _ in range(count)]
        query = InsertQuery(Automatic)
        query.insert_values(fields, objects)
        compiler = query.get_compiler(connection=postgres)
        result = compile_statement(compiler) if native else compiler.as_sql()
        ((sql, params),) = result
        values = []
        for obj in objects:
            assert type(obj.day) is date and type(obj.at) is time and type(obj.stamp) is datetime
            values.append((obj.day, obj.at, obj.stamp))
        expected = values[0] if count == 1 else tuple(map(list, zip(*values, strict=True)))
        assert params == expected
        return sql

    assert statement(True) == statement(False)


def test_raw_insert_keeps_the_original_automatic_field_expression(postgres):
    expression = Now()
    row = Automatic(stamp=expression)
    query = InsertQuery(Automatic)
    query.insert_values([Automatic._meta.get_field("stamp")], [row], raw=True)
    assert (
        compile_statement(query.get_compiler(connection=postgres)) == query.get_compiler(connection=postgres).as_sql()
    )
    assert row.stamp is expression


@pytest.mark.parametrize("batch", ["single", "mixed", "all"])
def test_native_default_without_a_field_default(postgres, batch):
    default = DatabaseDefault(Value(12))
    rows = [{"number": default, "flag": True}]
    if batch != "single":
        rows.append({"number": default if batch == "all" else 9, "flag": False})
    compare(postgres, rows)


@pytest.mark.parametrize("mixed", [False, True])
def test_explicit_default_keeps_columns_without_a_declared_default(postgres, mixed):
    value = DatabaseDefault(Value(12))
    rows = [{"number": value, "flag": True}, {"number": 4 if mixed else value, "flag": False}]
    stock = insert(postgres, rows).as_sql()
    actual = compile_statement(insert(postgres, rows), extensions=django.VERSION < (6, 1))
    assert actual == stock
    assert repr(actual) == repr(stock)


@pytest.mark.parametrize("name", ["number", "default_number"])
def test_explicit_default_resolves_its_child_only_on_older_django(postgres, name):
    rows = [{name: DatabaseDefault(F("missing")), "flag": False}]
    if django.VERSION >= (6, 1):
        compare(postgres, rows)
    else:
        assert compile_statement(insert(postgres, rows)) is None
        with pytest.raises(FieldError) as stock:
            insert(postgres, rows).as_sql()
        with pytest.raises(FieldError) as native:
            compile_statement(insert(postgres, rows), extensions=True)
        assert native.value.args == stock.value.args
