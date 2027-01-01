"""Built-in ordering transforms must retain their lookup registration semantics."""

from __future__ import annotations

import pytest
from django.core.exceptions import FieldError
from django.db import models
from django.db.models import F, Max, OuterRef, Subquery
from django.db.models.functions import Abs, Length, Lower, Upper
from django.test.utils import isolate_apps, register_lookup

from django_bolt._orm_eligibility import can_compile, can_compile_query
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_models import Author, BlogPost, Tag

check = functions.check
postgres = functions.postgres


@pytest.mark.parametrize("name", ["title__lower", "author__name__lower", "author__name__lower__length__abs"])
def test_order_by_registered_field_transform(postgres, name):
    with register_lookup(models.CharField, Lower, Length), register_lookup(models.IntegerField, Abs):
        check(postgres, BlogPost.objects.order_by("-" + name))
        check(postgres, BlogPost.objects.order_by(F(name).desc(nulls_last=True)).distinct(name))
        check(postgres, BlogPost.objects.order_by(name).distinct(name).values_list(name, "pk"))


def test_instance_transform_registration_is_live(postgres):
    field = BlogPost._meta.get_field("title")
    qs = BlogPost.objects.order_by("title__lower").distinct("title__lower")
    with register_lookup(field, Lower):
        check(postgres, qs)
    assert not can_compile_query(qs.query)


@pytest.mark.parametrize("expression", [Upper("author__name"), Lower(Upper("author__name"))])
def test_unresolved_function_over_related_field(postgres, expression):
    qs = BlogPost.objects.order_by(expression.desc(nulls_last=True), "pk")
    check(postgres, qs)
    check(postgres, qs.reverse())


@pytest.mark.parametrize("path", ["event__month", "event__date__year", "event__started__day"])
def test_order_by_transformed_date_foreign_key(postgres, path):
    with isolate_apps("tests"):

        class Event(models.Model):
            started = models.DateTimeField(primary_key=True)

            class Meta:
                app_label = "tests"
                ordering = ("started",)

        class Ticket(models.Model):
            event = models.ForeignKey(Event, models.CASCADE, null=True)

            class Meta:
                app_label = "tests"

        check(postgres, Ticket.objects.order_by(path))


def test_reused_subquery_with_cached_value_converter(postgres):
    dates = (
        BlogPost.objects.filter(author=OuterRef("pk"), title__icontains="news")
        .order_by()
        .values("author")
        .annotate(latest=Max("created_at"))
        .values("latest")
    )
    qs = Author.objects.annotate(latest=Subquery(dates)).order_by(F("latest").asc(nulls_first=True)).distinct()
    check(postgres, qs)
    compiler = qs.query.get_compiler(connection=postgres)
    compiler.get_converters(list(qs.query.annotations.values()))
    check(postgres, qs.reverse())
    qs.query.annotations["latest"].convert_value = unexpected
    assert not can_compile(compiler)


def unexpected(*args, **kwargs):
    raise AssertionError("Admission invoked an application hook.")


@pytest.mark.parametrize(
    ("cls", "method"),
    [
        (Lower, "__new__"),
        (Lower, "__init__"),
        (Lower, "resolve_expression"),
        (Lower, "as_postgresql"),
        (Lower, "get_source_expressions"),
        (Lower, "get_transform"),
        (models.CharField, "get_transform"),
        (models.expressions.Col, "get_transform"),
    ],
)
def test_replaced_transform_hooks_stay_off_the_loop(postgres, monkeypatch, cls, method):
    with register_lookup(models.CharField, Lower):
        qs = BlogPost.objects.order_by("title__lower")
        check(postgres, qs)
        monkeypatch.setattr(cls, method, unexpected, raising=False)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_chained_transform_lookup_shadowed_on_expression(postgres):
    class OverrideLength(models.Transform):
        lookup_name = "length"
        __init__ = unexpected

    with register_lookup(models.CharField, Lower, Length):
        qs = BlogPost.objects.order_by("title__lower__length")
        check(postgres, qs)
        with register_lookup(Lower, OverrideLength):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_unresolved_custom_transform_inside_builtin_function(postgres):
    class OverrideLower(models.Transform):
        lookup_name = "lower"
        __init__ = unexpected

    qs = BlogPost.objects.order_by(Upper("author__name__lower").desc(nulls_first=True))
    with register_lookup(models.CharField, Lower):
        check(postgres, qs)
        with register_lookup(Author._meta.get_field("name"), OverrideLower):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_missing_related_name_preserves_field_error(postgres):
    qs = BlogPost.objects.order_by("author__unknown_field")
    with pytest.raises(FieldError) as django_error:
        qs.query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(FieldError) as native_error:
        compile_statement(qs.query.clone().get_compiler(connection=postgres))
    assert native_error.value.args == django_error.value.args


def test_missing_related_name_cannot_invoke_custom_transform(postgres):
    class RegisteredTransform(models.Transform):
        lookup_name = "unknown_field"
        __init__ = unexpected

    qs = BlogPost.objects.order_by("author__unknown_field")
    with register_lookup(Author._meta.pk, RegisteredTransform):
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_conflicting_cached_and_current_lookup_is_not_resolved(postgres, monkeypatch):
    class OtherTransform(models.Transform):
        lookup_name = "lower"
        __init__ = unexpected

    qs = BlogPost.objects.order_by("title__lower")
    with register_lookup(models.CharField, Lower):
        check(postgres, qs)
        monkeypatch.setitem(models.CharField.get_class_lookups(), "lower", OtherTransform)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("operation", ["order", "values", "nested"])
def test_compound_paths_check_each_models_transform_registry(postgres, operation):
    class OverrideLower(models.Transform):
        lookup_name = "lower"
        __init__ = unexpected

    with register_lookup(models.CharField, Lower):
        authors = Author.objects.order_by()
        tags = Tag.objects.order_by()
        if operation == "order":
            qs = authors.union(tags).order_by("name__lower")
        elif operation == "values":
            qs = authors.union(tags).values("name__lower")
        else:
            qs = authors.union(authors.union(tags)).values("name__lower")
        with register_lookup(Tag._meta.get_field("name"), OverrideLower):
            assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("hook", ["get_col", "target_field", "get_path_info"])
def test_trimmed_relation_checks_originating_foreign_key(postgres, monkeypatch, hook):
    with register_lookup(models.IntegerField, Abs):
        qs = BlogPost.objects.values("title").order_by("author__abs")
        check(postgres, qs)
        monkeypatch.setattr(models.ForeignKey, hook, unexpected)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None


def test_cached_registration_on_intermediate_transform_is_validated(postgres, monkeypatch):
    class OtherLength(models.Transform):
        lookup_name = "length"
        __init__ = unexpected

    with register_lookup(models.CharField, Lower, Length):
        qs = BlogPost.objects.order_by("title__lower__length")
        check(postgres, qs)
        monkeypatch.setitem(Lower.get_class_lookups(), "length", OtherLength)
        assert compile_statement(qs.query.get_compiler(connection=postgres)) is None
