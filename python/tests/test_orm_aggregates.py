"""Validate aggregate inputs without resolving a query or opening a connection."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Avg, Count, F, Max, Min, Q, Sum
from django.db.models.expressions import BaseExpression, Col, Star
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import AggregateQuery

from django_bolt._orm_aggregates import compile_summary, native_summary, standard_count
from django_bolt._orm_compiler import SelectCache
from tests.test_models import BlogPost, Release, Tag


class Amount(models.IntegerField):
    def from_db_value(self, *args):
        raise AssertionError("The aggregate check called an application converter.")


class Account(models.Model):
    balance = Amount()

    class Meta:
        app_label = "orm_summary"


class Hook:
    def __get__(self, instance, owner):
        raise AssertionError("The aggregate check bound a descriptor.")

    def __call__(self, *args, **kwargs):
        raise AssertionError("The aggregate check ran an application method.")

    def __bool__(self):
        raise AssertionError("The aggregate check evaluated an application object.")


def test_field_names_and_aliases_follow_django_aggregate_order():
    args = (Sum("id"), Avg("pk", distinct=True), Max("name"))
    kwargs = {"total": Count("*"), "unique_ids": Count("pk", distinct=True), "first": Min("name")}
    assert native_summary(Tag, args, kwargs) == (
        ("total", "COUNT", "*", False),
        ("unique_ids", "COUNT", "pk", True),
        ("first", "MIN", "name", False),
        ("id__sum", "SUM", "id", False),
        ("pk__avg", "AVG", "pk", True),
        ("name__max", "MAX", "name", False),
    )
    assert tuple(kwargs) == ("total", "unique_ids", "first")
    assert "output_field" not in vars(args[0])


def test_positional_aliases_replace_keywords_in_place():
    args = (Count("id"), Count("id", distinct=True), Min("name"))
    kwargs = {"id__count": Max("pk"), "latest": Max("name")}
    assert native_summary(Tag, args, kwargs) == (
        ("id__count", "COUNT", "id", True),
        ("latest", "MAX", "name", False),
        ("name__min", "MIN", "name", False),
    )


@pytest.mark.parametrize(
    ("model", "args", "kwargs"),
    [
        (Tag, (), {}),
        (Tag, (Count("*"),), {}),
        (Tag, (), {"n": Count("*", distinct=True)}),
        (Tag, (), {"n": Sum("*")}),
        (Tag, (), {"n": Count("unknown")}),
        (Tag, (), {"n": Count(F("pk"))}),
        (Tag, (), {"n": Count("pk", filter=Q(name="abc"))}),
        (Tag, (), {"n": Sum("id", default=0)}),
        (Tag, (), {"n": Sum("id", output_field=models.FloatField())}),
        (Tag, (), {"n": Sum("id", function="custom")}),
        (Tag, (), {"n": Sum(F("pk") + 1)}),
        (Tag, (), {"n": models.StdDev("pk")}),
        (Tag, (), {"n": F("pk")}),
        (Tag, (), {"n": "pk"}),
        (Tag, (), {"id": Count("pk"), "total": Sum("id")}),
        (Tag, (Max("pk"),), {"pk": Min("id")}),
        (BlogPost, (), {"total": Count("author")}),
        (BlogPost, (), {"total": Count("author_id")}),
        (BlogPost, (), {"total": Count("author__name")}),
        (BlogPost, (), {"total": Count("tags")}),
        (Account, (), {"total": Avg("balance")}),
        (Release, (), {"total": Count("pk")}),
    ],
)
def test_leave_other_aggregations_to_django(model, args, kwargs):
    assert native_summary(model, args, kwargs) is None


@pytest.mark.parametrize("alias", ["", "not valid", "sum--", "sum%a", 'sum"', "*", 2])
def test_leave_non_identifier_aliases_to_django(alias):
    assert native_summary(Tag, (), {alias: Sum("id")}) is None


@pytest.mark.parametrize(
    ("owner", "method", "expression"),
    [
        (Sum, "as_postgresql", Sum("id")),
        (Sum, "__copy__", Sum("id")),
        (Sum, "distinct", Sum("id")),
        (Col, "_output_field_or_none", Max("pk")),
        (models.Aggregate, "as_sql", Sum("id")),
        (models.Aggregate, "default_alias", Count("id")),
        (models.Aggregate, "template", Max("id")),
        (Min, "function", Min("name")),
        (Count, "output_field", Count("id")),
        (Avg, "_resolve_output_field", Avg("id")),
        (Avg, "get_db_converters", Avg("id")),
        (models.FloatField, "get_db_converters", Avg("id")),
        (models.IntegerField, "from_db_value", Count("pk")),
        (models.CharField, "get_internal_type", Min("name")),
        (BaseExpression, "convert_value", Sum("id")),
        (BaseExpression, "_output_field_or_none", Sum("id")),
        (Avg, "contains_aggregate", Avg("id")),
        (models.FloatField, "__init__", Avg("pk")),
        (F, "resolve_expression", Sum("pk")),
        (Query, "check_alias", Count("pk")),
        (Query, "resolve_ref", Avg("id")),
        (Query, "get_aggregation", Min("name")),
        (models.QuerySet, "_validate_values_are_expressions", Max("pk")),
    ],
)
def test_recheck_class_hooks_without_binding_descriptors(monkeypatch, owner, method, expression):
    assert native_summary(Tag, (expression,), {}) is not None
    monkeypatch.setattr(owner, method, Hook(), raising=False)
    assert native_summary(Tag, (expression,), {}) is None


def test_recheck_the_shared_count_output_field(monkeypatch):
    assert native_summary(Tag, (), {"total": Count("*")})
    monkeypatch.setitem(vars(Count.output_field), "from_db_value", Hook())
    assert native_summary(Tag, (), {"total": Count("*")}) is None


@pytest.mark.parametrize("name", ["__init__", "get_compiler", "annotation_select", "clear_limits", "clear_ordering"])
def test_outer_query_overrides_decline_without_binding_descriptors(monkeypatch, name):
    assert standard_count()
    assert native_summary(Tag, (), {"total": Count("*")})
    monkeypatch.setattr(AggregateQuery, name, Hook())
    assert not standard_count()
    assert native_summary(Tag, (), {"total": Count("*")}) is None


def test_recheck_the_input_field(monkeypatch):
    assert native_summary(Tag, (Min("name"),), {})
    monkeypatch.setitem(vars(Tag._meta.get_field("name")), "get_db_converters", Hook())
    assert native_summary(Tag, (Min("name"),), {}) is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("function", "CUSTOM"),
        ("convert_value", Hook()),
        ("as_postgresql", Hook()),
        ("output_field", models.IntegerField()),
        ("distinct", True),
        ("filter", Hook()),
        ("extra", Hook()),
        ("source_expressions", Hook()),
        ("_constructor_args", (("pk",), {"distinct": Hook()})),
    ],
)
def test_reject_mutated_aggregate_instances(name, value):
    expression = Sum("pk")
    vars(expression)[name] = value
    assert native_summary(Tag, (expression,), {}) is None


@pytest.mark.parametrize("expression", [Count("*"), Min("name")])
def test_reject_a_modified_source(monkeypatch, expression):
    monkeypatch.setitem(vars(expression.source_expressions[0]), "resolve_expression", Hook())
    assert native_summary(Tag, (), {"n": expression}) is None


def test_reject_inconsistent_field_names_and_modified_star(monkeypatch):
    expression = Sum("pk")
    expression.source_expressions[0].name = "id"
    assert native_summary(Tag, (expression,), {}) is None
    monkeypatch.setattr(Star, "as_postgresql", Hook(), raising=False)
    assert native_summary(Tag, (), {"n": Count("*")}) is None


def test_reject_unknown_inputs_without_reading_them():
    class CustomCount(Count):
        def __getattribute__(self, name):
            raise AssertionError("The aggregate check read an application attribute.")

    class CustomArgs(tuple):
        def __iter__(self):
            raise AssertionError("The aggregate check consumed a lazy input.")

    assert native_summary(Tag, (object.__new__(CustomCount),), {}) is None
    assert native_summary(Tag, CustomArgs((Count("id"),)), {}) is None


@pytest.mark.parametrize("key", ["distinct", "name"])
def test_reject_custom_attribute_keys_without_calling_equality(key):
    class CustomKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise AssertionError("The aggregate check called application equality.")

    expression = Sum("pk")
    target = expression if key == "distinct" else expression.source_expressions[0]
    # A split instance dictionary can compare a new key with a deleted one.
    # Construct the input without triggering the hook under test.
    target.__dict__ = {CustomKey(k) if k == key else k: value for k, value in vars(target).items()}
    assert native_summary(Tag, (expression,), {}) is None


def test_cache_hits_recheck_aggregate_converters(monkeypatch):
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    cache = SelectCache()
    query = Tag.objects.filter(name="prefixed").query
    compiler = query.get_compiler(connection=wrapper)
    builds = []

    def build():
        resolved = query.clone()
        resolved.clear_select_clause()
        resolved.add_annotation(Count("pk"), "total")
        builds.append(resolved)
        return resolved.get_compiler(connection=wrapper)

    first = compile_summary(cache, compiler, (), {"total": Count("pk")}, build)
    assert first is not None and first[1] == ("prefixed",)
    assert compile_summary(cache, compiler, (), {"total": Count("pk")}, build) == first
    assert len(builds) == 1
    monkeypatch.setattr(Count, "get_db_converters", Hook())
    assert compile_summary(cache, compiler, (), {"total": Count("pk")}, build) is None
    assert len(builds) == 1


def test_do_not_bind_a_replaced_converter_factory(monkeypatch):
    assert native_summary(Tag, (Avg("pk"),), {})
    monkeypatch.setattr(vars(BaseExpression)["convert_value"], "func", Hook())
    assert native_summary(Tag, (Avg("pk"),), {}) is None
