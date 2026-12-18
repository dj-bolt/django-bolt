"""Late PostgreSQL transforms over annotations, including their lookup hooks."""

from __future__ import annotations

import pytest
from django.contrib.postgres.aggregates import ArrayAgg, JSONBAgg
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField, array
from django.db import models
from django.db.models import F, OuterRef, Value
from django.db.models.fields import json
from django.db.models.functions import Coalesce, JSONObject, Lower

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


def compare(postgres, rows):
    # Compile natively first. The control path may cache an annotation's
    # output field while resolving an ordering path.
    native = rows.query.clone().get_compiler(connection=postgres)
    statement = compile_statement(native)
    assert statement is not None
    sql, params = statement
    control = rows.query.clone().get_compiler(connection=postgres)
    expected_sql, expected_params = control.as_sql()
    assert sql == expected_sql
    # psycopg's Jsonb wrappers compare by identity.
    assert [(type(p), getattr(p, "obj", p)) for p in params] == [
        (type(p), getattr(p, "obj", p)) for p in expected_params
    ]
    assert native.annotation_col_map == control.annotation_col_map
    assert native.has_extra_select == control.has_extra_select
    assert postgres.connection is None


@pytest.mark.parametrize(
    ("expr", "path"),
    [
        (JSONBAgg("rank"), "0"),
        (JSONBAgg(JSONObject(score=F("rank")), order_by="-rank"), "0__score"),
        (JSONBAgg("rank", default=[]), "0"),
        (ArrayAgg(F("rank") + 1), "0"),
        (ArrayAgg("owner"), "0"),
        (ArrayAgg("rank"), "0_2__len"),
        (ArrayAgg(Lower("label")), "0_2__1"),
        (ArrayAgg("rank", default=[]), "len"),
        (ArrayAgg(JSONObject(score=F("rank"))), "0__score"),
        (Coalesce(JSONObject(score=F("rank")), Value({}, output_field=models.JSONField())), "score"),
    ],
)
@pytest.mark.parametrize("named", [True, False])
def test_order_by_transformed_aggregate(postgres, expr, path, named):
    name = f"items__{path}"
    order = f"-{name}" if named else F(name).desc(nulls_last=True)
    rows = Item.objects.values("live").annotate(items=expr).order_by(order)
    compare(postgres, rows)


@pytest.mark.parametrize("path", ["0", "len", "0_2__len"])
@pytest.mark.parametrize("named", [True, False])
def test_order_by_array_subquery(postgres, path, named):
    nested = Item.objects.filter(owner=OuterRef("pk")).values("rank").order_by("-rank")
    key = f"items__{path}"
    rows = Item.objects.annotate(items=ArraySubquery(nested)).order_by(key if named else F(key).asc())
    compare(postgres, rows)


@pytest.mark.parametrize("aggregate", [ArrayAgg, JSONBAgg])
def test_hidden_postgres_aggregate_ordering(postgres, aggregate):
    rows = Item.objects.values("live").alias(items=aggregate("rank")).order_by("items")
    compare(postgres, rows)


def unexpected(*args, **kwargs):
    raise AssertionError("The guarded compiler must not invoke application code.")


@pytest.mark.parametrize(
    ("expr", "path", "owner", "hook"),
    [
        (ArrayAgg("rank"), "0", ArrayAgg, "get_transform"),
        (ArrayAgg("rank"), "0", ArrayField, "__init__"),
        (ArrayAgg("rank"), "0", ArrayField, "__setattr__"),
        (ArrayAgg("rank"), "0", array.IndexTransformFactory, "__call__"),
        (ArrayAgg("rank"), "0_2__len", array.SliceTransform, "get_transform"),
        (ArrayAgg("rank"), "0_2__len", array.SliceTransformFactory, "__init__"),
        (ArrayAgg("rank"), "0_2__len", models.Func, "__new__"),
        (ArrayAgg(JSONObject(score=F("rank"))), "0__score", JSONObject, "copy"),
        (JSONBAgg("rank"), "0", JSONBAgg, "copy"),
        (JSONBAgg("rank"), "0", json.KeyTransformFactory, "__call__"),
        (JSONBAgg("rank"), "0", json.KeyTransformFactory, "__setattr__"),
        (JSONBAgg("rank"), "0", json.KeyTransform, "copy"),
        (JSONBAgg("rank"), "0", models.JSONField, "get_transform"),
    ],
)
def test_replaced_hooks_are_not_invoked(postgres, monkeypatch, expr, path, owner, hook):
    rows = Item.objects.values("live").annotate(items=expr).order_by(f"items__{path}")
    compare(postgres, rows)
    monkeypatch.setattr(owner, hook, unexpected)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("aggregate", [ArrayAgg, JSONBAgg])
def test_replaced_output_descriptor_is_not_bound(postgres, monkeypatch, aggregate):
    rows = Item.objects.values("live").annotate(items=aggregate("rank")).order_by("items__0")
    monkeypatch.setattr(aggregate, "output_field", property(unexpected))
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    ("expr", "path", "owner", "name"),
    [
        (ArrayAgg("rank"), "0", ArrayField, "0"),
        (ArrayAgg("rank"), "0_2__len", array.SliceTransform, "len"),
        (ArrayAgg(JSONObject(score=F("rank"))), "0__score", array.IndexTransform, "score"),
        (JSONBAgg("rank"), "0", models.JSONField, "0"),
        (JSONBAgg(JSONObject(score=F("rank"))), "0__score", json.KeyTransform, "score"),
    ],
)
def test_cached_application_transform_takes_precedence(postgres, monkeypatch, expr, path, owner, name):
    class ApplicationTransform(models.Transform):
        __init__ = unexpected

    rows = Item.objects.values("live").annotate(items=expr).order_by(f"items__{path}")
    compare(postgres, rows)
    monkeypatch.setitem(owner.get_class_lookups(), name, ApplicationTransform)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_subquery_uses_its_cached_array_field_registry(postgres, monkeypatch):
    nested = Item.objects.order_by().values("rank")
    rows = Item.objects.annotate(items=ArraySubquery(nested)).order_by("items__0")
    field = rows.query.annotations["items"].output_field
    monkeypatch.setattr(field, "get_transform", unexpected)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("key", ["pk", "owner"])
@pytest.mark.parametrize("subquery", [True, False])
def test_primary_key_arrays(postgres, key, subquery):
    if subquery:
        nested = Item.objects.filter(owner=OuterRef("pk")).values(key).order_by("rank")
        expr = ArraySubquery(nested)
    else:
        expr = ArrayAgg(key, default=[])
    rows = Item.objects.values("live").annotate(items=expr).order_by("items__0")
    compare(postgres, rows)


def test_array_element_cast_uses_custom_autofield_hook_off_loop(postgres, monkeypatch):
    rows = Item.objects.values("live").annotate(items=ArrayAgg("owner", default=[])).order_by("items__0")
    compare(postgres, rows)
    monkeypatch.setattr(models.AutoField, "db_type", unexpected)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def test_custom_primary_key_field_is_not_a_stock_array_element(postgres):
    class CustomKey(models.AutoField):
        db_type = unexpected

    expr = Value([], output_field=ArrayField(CustomKey(primary_key=True)))
    rows = Item.objects.values("live").annotate(items=expr).order_by("items__0")
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize(
    ("owner", "hook"),
    [
        (models.ForeignKey, "db_type"),
        (models.ForeignKey, "target_field"),
        (models.AutoField, "rel_db_type"),
    ],
)
def test_array_subquery_declines_custom_relationship_hooks(postgres, monkeypatch, owner, hook):
    nested = Item.objects.filter(owner=OuterRef("pk")).values("owner")
    rows = Item.objects.values("live").annotate(items=ArraySubquery(nested)).order_by("items__0")
    compare(postgres, rows)
    monkeypatch.setattr(owner, hook, property(unexpected) if hook == "target_field" else unexpected)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("attribute", ["from_db_value", "db_collation"])
def test_array_construction_does_not_read_custom_element_metadata(postgres, monkeypatch, attribute):
    rows = Item.objects.values("live").annotate(items=ArrayAgg("rank")).order_by("items__0")
    compare(postgres, rows)
    monkeypatch.setattr(models.SmallIntegerField, attribute, property(unexpected), raising=False)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
