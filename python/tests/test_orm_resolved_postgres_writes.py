"""PostgreSQL-specific field adapters must be stock before native writes run."""

from __future__ import annotations

from datetime import date

import pytest
from django.contrib.postgres.fields import (
    ArrayField,
    BigIntegerRangeField,
    DateRangeField,
    HStoreField,
    IntegerRangeField,
)
from django.contrib.postgres.functions import RandomUUID, TransactionNow
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.postgresql.psycopg_any import DateRange, NumericRange
from django.db.models import Case, F, Value, When
from django.db.models.functions import Cast
from django.db.models.sql import DeleteQuery, InsertQuery, UpdateQuery

from django_bolt import _orm_native
from django_bolt._orm_eligibility import can_compile
from django_bolt._orm_resolved import compile_statement

from .test_orm_resolved_writes import compare


class Document(models.Model):
    values = ArrayField(models.IntegerField(), size=4, null=True)
    grid = ArrayField(ArrayField(models.CharField(max_length=8)), null=True)
    data = HStoreField(null=True)
    metadata = ArrayField(models.JSONField(), null=True)
    ips = ArrayField(models.GenericIPAddressField(), null=True)
    period = IntegerRangeField(null=True)
    dates = DateRangeField(null=True)
    bands = ArrayField(IntegerRangeField(), null=True)
    wide_bands = ArrayField(BigIntegerRangeField(), null=True)
    stamp = models.DateTimeField(null=True)
    token = models.UUIDField(null=True)

    class Meta:
        app_label = "resolved_postgres_writes"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def insert(fields):
    query = InsertQuery(Document)
    rows = [Document(values=[1, 2], grid=[["one"]], data={"a": 1, "b": None}), Document(values=[], grid=None)]
    query.insert_values([Document._meta.get_field(name) for name in fields], rows)
    return query


@pytest.mark.parametrize("fields", [("values", "grid"), ("data",), ("values", "grid", "data")])
def test_postgres_batch_placeholders_and_parameters(postgres, fields):
    compare(insert(fields), postgres)


def test_postgres_integer_range_array_casts(postgres):
    query = insert(("bands", "wide_bands"))
    query.objs[0].bands = [NumericRange(1, 3)]
    query.objs[1].wide_bands = [NumericRange(4, 10)]
    compare(query, postgres)


@pytest.mark.parametrize("value", [None, [2, 3], F("values")])
def test_postgres_update_keeps_type_casts(postgres, value):
    query = Document.objects.filter(pk=1).query.chain(UpdateQuery)
    query.add_update_values({"values": value, "data": {"number": 2, "unknown": None}})
    compare(query, postgres)


def test_delete_by_key_on_array_model(postgres):
    compare(Document.objects.filter(pk__in=[2, 4]).query.chain(DeleteQuery), postgres)


@pytest.mark.parametrize("scope", ["column", "element", "class", "hstore", "descriptor", "type"])
def test_postgres_custom_adapters_stay_with_django(postgres, monkeypatch, scope):
    compiler = insert(("values", "grid", "data")).get_compiler(connection=postgres)
    assert can_compile(compiler)
    field = Document._meta.get_field("values")

    def unexpected(*args, **kwargs):
        raise AssertionError("A custom field hook ran during write eligibility")

    if scope == "column":
        monkeypatch.setattr(field, "get_db_prep_save", unexpected)
    elif scope == "element":
        monkeypatch.setattr(field.base_field, "get_prep_value", unexpected)
    elif scope == "class":
        monkeypatch.setattr(ArrayField, "pre_save", unexpected)
    elif scope == "hstore":
        monkeypatch.setattr(HStoreField, "get_prep_value", unexpected)
    elif scope == "type":
        monkeypatch.setattr(field, "size", object())
    else:
        monkeypatch.setattr(ArrayField, "base_field", property(unexpected), raising=False)
    assert not can_compile(compiler)
    assert compile_statement(compiler) is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("values", [1, 2]),
        ("grid", [["one", "two"]]),
        ("metadata", [{"a": "b"}]),
        ("ips", ["192.0.2.1"]),
        ("data", {1: 2, "b": None}),
        ("period", NumericRange(1, 10)),
        ("dates", DateRange(date(2024, 1, 1), date(2024, 2, 1))),
        ("stamp", TransactionNow()),
        ("token", RandomUUID()),
    ],
)
def test_postgres_bulk_insert_and_case_update(postgres, name, value):
    field = Document._meta.get_field(name)
    create = InsertQuery(Document)
    create.insert_values([field], [Document(**{name: value}), Document(**{name: value})])
    update = Document.objects.filter(pk__in=[1, 2]).query.chain(UpdateQuery)
    expression = value if hasattr(value, "resolve_expression") else Value(value, output_field=field)
    cases = Case(When(pk=1, then=expression), When(pk=2, then=expression), output_field=field)
    update.add_update_values({name: Cast(cases, output_field=field)})
    for query in (create, update):
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        actual = compile_statement(query.get_compiler(connection=postgres))
        # psycopg Jsonb wrappers compare by identity.
        assert repr(actual) == repr(expected)


@pytest.mark.parametrize("hook", ["encoder", "decoder", "converter"])
def test_json_array_customizations_are_never_invoked(postgres, monkeypatch, hook):
    query = insert(("metadata",))
    compiler = query.get_compiler(connection=postgres)
    field = Document._meta.get_field("metadata")
    assert can_compile(compiler)

    def unexpected(*args, **kwargs):
        raise AssertionError("custom JSON hook ran")

    if hook == "converter":
        monkeypatch.setattr(field, "from_db_value", unexpected)
    else:
        monkeypatch.setattr(field.base_field, hook, unexpected)
    assert not can_compile(compiler)
    assert compile_statement(compiler) is None


def test_insert_range_expression_and_database_default(postgres):
    class Interval(models.Model):
        span = IntegerRangeField(db_default=(1, 5))

        class Meta:
            app_label = "resolved_postgres_writes"

    field = Interval._meta.get_field("span")
    query = InsertQuery(Interval)
    query.insert_values([field], [Interval()])
    compare(query, postgres)
    query.insert_values([field], [Interval(span=Value(None, output_field=field))])
    compare(query, postgres)


def test_dormant_array_converters_require_plain_null_in_every_row(postgres, monkeypatch):
    class Label(models.SmallIntegerField):
        def get_prep_value(self, value):
            raise AssertionError("custom element preparation ran")

        def from_db_value(self, value, expression, connection):
            raise AssertionError("custom element conversion ran")

    class Tagged(models.Model):
        labels = ArrayField(Label(), null=True)
        ips = ArrayField(models.GenericIPAddressField())

        class Meta:
            app_label = "resolved_postgres_writes"

    labels = Tagged._meta.get_field("labels")
    ips = Tagged._meta.get_field("ips")
    query = InsertQuery(Tagged)
    rows = [Tagged(ips=["192.0.2.2"]), Tagged(ips=[])]
    query.insert_values([labels, ips], rows)
    compare(query, postgres)
    compare(Tagged.objects.filter(ips=["192.0.2.2"]).query, postgres)
    direct = Tagged.objects.values("labels").query.get_compiler(connection=postgres)
    assert not can_compile(direct)
    update = Tagged.objects.filter(pk=1).query.chain(UpdateQuery)
    update.add_update_values({"labels": [2]})
    assert not can_compile(update.get_compiler(connection=postgres))
    for value in ([1], [], Value(None, output_field=labels)):
        rows[1].labels = value
        compiler = query.get_compiler(connection=postgres)
        assert not can_compile(compiler)
        assert compile_statement(compiler) is None
    rows[1].labels = None

    def unexpected(*args):
        raise AssertionError("custom SQL type hook ran")

    monkeypatch.setattr(Label, "db_type", unexpected)
    assert not can_compile(query.get_compiler(connection=postgres))


def test_placeholder_override_only_allows_the_implicit_projection(postgres):
    class Number(models.IntegerField):
        def get_placeholder_sql(self, value, compiler, connection):
            raise AssertionError("custom placeholder evaluated by native compiler")

    class Counter(models.Model):
        value = Number()

        class Meta:
            app_label = "resolved_postgres_writes"

    compare(Counter.objects.all().query, postgres)
    query = InsertQuery(Counter)
    query.insert_values([Counter._meta.get_field("value")], [Counter(value=1)])
    compiler = query.get_compiler(connection=postgres)
    assert not can_compile(compiler)
    assert compile_statement(compiler) is None
