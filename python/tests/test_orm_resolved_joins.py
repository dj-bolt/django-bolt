"""Compare the resolved renderer's joins and parameters with PostgreSQL Django."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import FilteredRelation, Q
from django.test.utils import isolate_apps

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def entries(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    with isolate_apps("tests"):

        class Entry(models.Model):
            title = models.CharField(max_length=20)
            parent = models.ForeignKey("self", models.CASCADE, null=True, related_name="children")

            class Meta:
                app_label = "tests"
                db_table = "join entry"

        yield Entry.objects


def assert_matches(queryset):
    connection = DatabaseWrapper({"OPTIONS": {}})
    expected = queryset.query.clone().get_compiler(connection=connection).as_sql()
    actual = compile_statement(queryset.query.get_compiler(connection=connection))
    assert actual == expected
    assert [type(v) for v in actual[1]] == [type(v) for v in expected[1]]
    assert connection.connection is None


@pytest.mark.parametrize(
    "condition",
    [
        Q(parent__pk=7),  # A trimmed join still has an alias with zero references.
        Q(parent__parent__title="ancestor"),
        Q(children__title="child"),
        Q(title="root") | Q(parent__title="other"),
    ],
)
def test_self_join_types_and_aliases(entries, condition):
    assert_matches(entries.filter(condition))


@pytest.mark.parametrize("condition", [Q(children__title="on"), ~Q(children__pk__in=[])])
def test_filtered_relation_parameters_precede_where(entries, condition):
    qs = entries.alias(matching=FilteredRelation("children", condition=condition))
    assert_matches(qs.filter(matching__isnull=False, title="where"))


def test_extra_tables_do_not_repeat_referenced_aliases(entries):
    assert_matches(entries.extra(tables=[entries.model._meta.db_table, "second table"]))


def test_foreign_object_casts_right_column_to_left_type(entries):
    class Edge(models.Model):
        ref = models.SmallIntegerField()
        link = models.ForeignObject(entries.model, models.CASCADE, from_fields=("ref",), to_fields=("id",))

        class Meta:
            app_label = "tests"

    assert_matches(Edge.objects.filter(link__title="target"))


def test_reverse_ordering_uses_query_name_and_respects_hooks(entries, monkeypatch):
    class Review(models.Model):
        entry = models.ForeignKey(entries.model, models.CASCADE, related_name="reviews", related_query_name="rating")
        score = models.IntegerField()

        class Meta:
            app_label = "tests"

    qs = entries.order_by("-rating__score")
    assert_matches(qs)
    assert_matches(entries.order_by(models.F("rating__score").asc()))

    def unexpected(*args, **kwargs):
        raise AssertionError("Inspected a custom join restriction")

    monkeypatch.setattr(Review._meta.get_field("entry"), "get_extra_restriction", unexpected)
    assert compile_statement(qs.query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))) is None


def test_ordering_checks_both_many_to_many_directions(entries, monkeypatch):
    class Collection(models.Model):
        title = models.CharField(max_length=20)
        items = models.ManyToManyField(entries.model, related_name="collections")

        class Meta:
            app_label = "tests"

    queries = (entries.order_by("collections__title"), Collection.objects.order_by("items__title"))
    for qs in queries:
        assert_matches(qs)

    def unexpected():
        raise AssertionError("Invoked a custom through field selector")

    monkeypatch.setattr(Collection._meta.get_field("items"), "m2m_field_name", unexpected)
    for qs in queries:
        assert compile_statement(qs.query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))) is None


@pytest.mark.parametrize("hook", ["get_extra_restriction", "prepare_join_on_clause"])
def test_custom_join_hooks_stay_with_django(entries, monkeypatch, hook):
    def unexpected(*args, **kwargs):
        raise AssertionError("Native compilation called a custom join hook")

    connection = DatabaseWrapper({"OPTIONS": {}})
    query = entries.filter(parent__title="other").query
    target = connection.ops if hook == "prepare_join_on_clause" else entries.model._meta.get_field("parent")
    monkeypatch.setattr(target, hook, unexpected)
    assert compile_statement(query.get_compiler(connection=connection)) is None
