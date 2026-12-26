"""Validate native generic joins without allowing a content-type cache miss to perform I/O."""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, models, router
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.fields.related_lookups import RelatedExact
from django.test.utils import isolate_apps, register_lookup

from django_bolt import _orm_native
from django_bolt._orm_eligibility import can_compile_query
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def generic_models(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    monkeypatch.setattr(router, "routers", [])
    manager = ContentType.objects
    monkeypatch.setattr(manager, "_cache", {})
    with isolate_apps("tests"):

        class Label(models.Model):
            content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, db_column="type key")
            object_id = models.PositiveIntegerField()
            content_object = GenericForeignKey()
            text = models.TextField()

            class Meta:
                app_label = "tests"

        class Bookmark(models.Model):
            title = models.TextField()
            labels = GenericRelation(Label, related_query_name="bookmark")

            class Meta:
                app_label = "tests"

        manager._add_to_cache(DEFAULT_DB_ALIAS, ContentType(id=42, app_label="tests", model="bookmark"))
        yield Bookmark, Label


def test_content_type_restriction_and_parameters_match_django_in_both_directions(generic_models):
    bookmark, label = generic_models
    selected = models.FilteredRelation("labels", condition=models.Q(labels__text="tag"))
    queries = (
        bookmark.objects.filter(labels__text="tag"),
        label.objects.filter(bookmark__title="read"),
        bookmark.objects.alias(chosen=selected).filter(chosen__isnull=False, title="read"),
    )
    connection = DatabaseWrapper({"OPTIONS": {}})
    for qs in queries:
        expected = qs.query.clone().get_compiler(connection=connection).as_sql()
        sql, params = compile_statement(qs.query.get_compiler(connection=connection))
        assert (sql, params) == expected
        assert params[0] == 42
    assert connection.connection is None


def test_empty_cache_or_custom_routing_leaves_the_query_with_django(generic_models, monkeypatch):
    bookmark, _ = generic_models
    query = bookmark.objects.filter(labels__text="tag").query
    assert can_compile_query(query, sql_only=True)
    with monkeypatch.context() as patch:
        patch.setattr(router, "routers", [object()])
        assert not can_compile_query(query, sql_only=True)
    ContentType.objects.clear_cache()
    assert not can_compile_query(query, sql_only=True)
    assert compile_statement(query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))) is None


def test_custom_generic_join_hooks_are_never_called_during_eligibility(generic_models, monkeypatch):
    bookmark, label = generic_models
    query = bookmark.objects.filter(labels__text="tag").query
    assert can_compile_query(query, sql_only=True)

    def unexpected(*args, **kwargs):
        raise AssertionError("Eligibility called a custom generic join hook.")

    field = bookmark._meta.get_field("labels")
    for owner, method in (
        (ContentType.objects, "get_for_model"),
        (type(ContentType.objects), "_get_from_cache"),
        (GenericRelation, "get_extra_restriction"),
        (field, "get_content_type"),
        (field.remote_field, "get_extra_restriction"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(owner, method, unexpected)
            assert not can_compile_query(query, sql_only=True)

    class CustomExact(RelatedExact):
        as_sql = unexpected

    with register_lookup(label._meta.get_field("content_type"), CustomExact):
        assert not can_compile_query(query, sql_only=True)
    assert can_compile_query(query, sql_only=True)


def test_generic_relation_ordering_validates_the_whole_path(generic_models, monkeypatch):
    bookmark, label = generic_models
    forward = bookmark.objects.order_by("labels__text")
    reverse = label.objects.order_by("-bookmark__title")
    connection = DatabaseWrapper({"OPTIONS": {}})
    for rows in (forward, reverse):
        sql = rows.query.clone().get_compiler(connection=connection).as_sql()
        assert compile_statement(rows.query.clone().get_compiler(connection=connection)) == sql

    def unexpected(*args):
        raise AssertionError("A custom path hook ran during eligibility")

    monkeypatch.setattr(GenericRelation, "get_path_info", unexpected)
    assert not can_compile_query(forward.query, sql_only=True)
    assert not can_compile_query(reverse.query, sql_only=True)


def test_migration_only_router_and_dynamic_read_routes(generic_models, monkeypatch):
    class SchemaRouter:
        def allow_migrate(self, *args, **kwargs):
            raise AssertionError("A migration hook ran during a SELECT")

    def unexpected(*args):
        raise AssertionError("Eligibility tried to bind a router method")

    bookmark, _ = generic_models
    query = bookmark.objects.filter(labels__text="tag").query
    active = SchemaRouter()
    monkeypatch.setattr(router, "routers", [active])
    connection = DatabaseWrapper({"OPTIONS": {}})
    sql = query.clone().get_compiler(connection=connection).as_sql()
    assert compile_statement(query.clone().get_compiler(connection=connection)) == sql
    for owner, name, value in (
        (active, "db_for_read", unexpected),
        (SchemaRouter, "db_for_read", property(unexpected)),
        (SchemaRouter, "__getattr__", unexpected),
        (SchemaRouter, "__getattribute__", unexpected),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, value, raising=False)
            assert not can_compile_query(query, sql_only=True)


def test_form_only_generic_relation_and_method_replacement(generic_models, monkeypatch):
    class FormRelation(GenericRelation):
        def save_form_data(self, *args):
            raise AssertionError("A form hook ran during SQL compilation")

    _, label = generic_models

    class Shelf(models.Model):
        labels = FormRelation(label)

        class Meta:
            app_label = "tests"

    ContentType.objects._add_to_cache(DEFAULT_DB_ALIAS, ContentType(id=43, app_label="tests", model="shelf"))
    query = Shelf.objects.annotate(count=models.Count("labels")).query
    connection = DatabaseWrapper({"OPTIONS": {}})
    expected = query.clone().get_compiler(connection=connection).as_sql()
    assert compile_statement(query.clone().get_compiler(connection=connection)) == expected

    def unexpected(*args):
        raise AssertionError("A custom restriction must stay on the application thread")

    monkeypatch.setattr(FormRelation, "get_extra_restriction", unexpected)
    assert not can_compile_query(query, sql_only=True)
