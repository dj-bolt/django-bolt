"""Late ORDER BY transforms on PostgreSQL annotations must use Django's output fields."""

from __future__ import annotations

import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField, DateRangeField, DateTimeRangeField, HStoreField
from django.db import models
from django.db.models import Case, F, OuterRef, Value, When
from django.db.models.functions import Coalesce
from django.test.utils import isolate_apps

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


def check(postgres, query):
    # A cloned Query can share an annotation's output_field cache. Give
    # each compiler a fresh expression, including the inner SELECT.
    expected = query().query.get_compiler(connection=postgres).as_sql()
    actual = compile_statement(query().query.get_compiler(connection=postgres))
    assert actual == expected
    assert postgres.connection is None


@pytest.fixture(scope="module")
def records():
    with isolate_apps("tests"):

        class Record(models.Model):
            dates = DateRangeField()
            times = DateTimeRangeField()
            history = ArrayField(DateRangeField())
            attrs = HStoreField()
            docs = ArrayField(models.JSONField())
            data = models.JSONField()
            tags = ArrayField(models.IntegerField())
            backup = ArrayField(models.IntegerField())

            class Meta:
                app_label = "tests"

        yield Record.objects


@pytest.mark.parametrize(
    ("expression", "suffix"),
    [
        (F("dates__endswith"), "month"),
        (F("times__startswith"), "date__year"),
        (F("history__0"), "startswith__year"),
        (F("history__0__endswith"), "year"),
        (F("attrs__keys"), "len"),
        (F("attrs__values"), "0"),
        (F("docs__0"), "name"),
        (F("docs__0__address"), "city"),
        (F("data__names"), "0"),
        (F("tags__0_2"), "0"),
        (F("tags")[:2], "len"),
        (Case(When(pk=1, then=F("tags")), default=F("backup")), "len"),
        (Case(When(pk=1, then=None), default=F("tags")), "len"),
        (Case(default=F("dates")), "startswith__year"),
        (Coalesce(Value(None), F("attrs")), "keys__len"),
    ],
)
@pytest.mark.parametrize("expression_order", [True, False])
def test_transformed_annotation_ordering(records, postgres, expression, suffix, expression_order):
    key = "entry__" + suffix
    # F() can leave output_field uncached until the compiler resolves it.
    order = F(key).desc(nulls_last=True) if expression_order else "-" + key
    check(postgres, lambda: records.annotate(entry=expression).values("entry").order_by(order))


@pytest.mark.parametrize("source", ["aggregate", "subquery"])
@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("dates__startswith", "0__year"),
        ("attrs__keys", "0__0"),
        ("history__0", "0__startswith"),
        ("docs__0", "0__name"),
        ("tags__0", "len"),
    ],
)
def test_order_by_transformed_array_elements(records, postgres, source, field, path):
    def query():
        if source == "aggregate":
            rows = records.values("pk").annotate(items=ArrayAgg(field))
        else:
            inner = records.filter(pk=OuterRef("pk")).values(field)
            rows = records.annotate(items=ArraySubquery(inner)).values("items")
        return rows.order_by(F("items__" + path).asc(nulls_last=True))

    check(postgres, query)


def forbidden(*args, **kwargs):
    raise AssertionError("An application hook must not run during the native preview")


@pytest.mark.parametrize("conditional", [True, False])
def test_typed_null_retains_its_field_registry(records, postgres, conditional):
    class ApplicationLength(models.Transform):
        lookup_name = "len"
        __init__ = forbidden

    field = ArrayField(models.IntegerField())
    field.register_lookup(ApplicationLength)
    empty = Value(None, output_field=field)
    expr = Case(When(pk=1, then=empty), default=F("tags")) if conditional else Coalesce(empty, F("tags"))
    rows = records.annotate(items=expr).values("items").order_by(F("items__len"))
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("override", ["registered", "field", "output", "lookup", "inference"])
def test_replaced_transform_hooks_stay_in_django(records, postgres, monkeypatch, override):
    def query():
        return records.annotate(keys=F("attrs__keys")).values("keys").order_by(F("keys__len"))

    check(postgres, query)
    rows = query()
    expr = rows.query.annotations["keys"]
    if override == "registered":
        monkeypatch.setitem(type(expr).get_class_lookups(), "len", forbidden)
    elif override == "field":
        monkeypatch.setattr(expr.output_field, "get_transform", forbidden)
    elif override == "output":
        monkeypatch.setattr(type(expr), "output_field", property(forbidden))
    elif override == "lookup":
        monkeypatch.setattr(expr, "get_transform", forbidden)
    else:
        monkeypatch.setattr(expr, "get_source_fields", forbidden)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("name", ["target", "field"])
def test_array_subquery_checks_the_inner_field_access(records, postgres, monkeypatch, name):
    def query():
        inner = records.filter(pk=OuterRef("pk")).values("dates__startswith")
        return records.annotate(items=ArraySubquery(inner)).values("items").order_by(F("items__0__year"))

    check(postgres, query)
    rows = query()
    source = rows.query.annotations["items"].query.select[0]
    monkeypatch.setattr(type(source), name, property(forbidden), raising=False)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
