"""Inspect relation paths used by the resolved compiler without running application hooks."""

from __future__ import annotations

from django.db import models
from django.db.models import FilteredRelation, Q
from django.db.models.lookups import Exact
from django.test.utils import isolate_apps, register_lookup

from django_bolt._orm_direct import _can_build
from django_bolt._orm_eligibility import can_compile_query
from tests.test_models import Author, BlogPost


def _unreachable(*args, **kwargs):
    raise AssertionError("Eligibility ran an application hook.")


def test_select_related_with_filtered_alias_checks_unresolved_lookups(monkeypatch):
    relation = FilteredRelation("author", condition=Q(author__name="Ada") | Q(author__bio__icontains="Python"))
    qs = BlogPost.objects.annotate(writer=relation).select_related("writer").order_by("writer__pk")
    query = qs.query
    assert can_compile_query(query)

    class Rewrite(Exact):
        as_sql = _unreachable

    with register_lookup(Author._meta.get_field("name"), Rewrite):
        assert not can_compile_query(query)
    assert can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(FilteredRelation, "resolve_expression", _unreachable)
        assert not can_compile_query(query)
    monkeypatch.setattr(query._filtered_relations["writer"], "clone", _unreachable)
    assert not can_compile_query(query)


def test_filtered_reverse_join_validates_both_tables_before_traversing(monkeypatch):
    relation = FilteredRelation("posts", condition=Q(posts__published=True))
    qs = Author.objects.annotate(chosen=relation).select_related("chosen__author").order_by("chosen__pk")
    assert can_compile_query(qs.query)
    with monkeypatch.context() as patch:
        patch.setattr(BlogPost._meta.get_field("title"), "select_format", _unreachable)
        assert not can_compile_query(qs.query)
    monkeypatch.setattr(BlogPost._meta.get_field("author").remote_field, "get_extra_restriction", _unreachable)
    assert not can_compile_query(qs.query)


def test_fixed_filtered_join_checks_the_actual_resolved_expression(monkeypatch):
    chosen = FilteredRelation("posts", condition=Q(posts__author=Author(pk=1)))
    rows = Author.objects.annotate(chosen=chosen).filter(chosen__published=True)
    query = rows.query
    assert can_compile_query(query, sql_only=True)
    assert not can_compile_query(rows.select_related("chosen").query, sql_only=True)
    assert not can_compile_query(rows.order_by("chosen__pk").query, sql_only=True)
    relation = query.alias_map["chosen"].filtered_relation
    with monkeypatch.context() as patch:
        patch.setattr(type(query.alias_map["chosen"]), "as_sql", _unreachable)
        assert not can_compile_query(query, sql_only=True)
    with monkeypatch.context() as patch:
        patch.setattr(FilteredRelation, "as_sql", _unreachable)
        assert not can_compile_query(query, sql_only=True)
    with monkeypatch.context() as patch:
        patch.setattr(relation.resolved_condition, "as_sql", _unreachable)
        assert not can_compile_query(query, sql_only=True)
    assert can_compile_query(query, sql_only=True)


def test_fixed_filtered_join_uses_resolved_columns_for_related_references():
    chosen = FilteredRelation("posts", condition=Q(posts__title__icontains=models.F("posts__content")))
    rows = Author.objects.annotate(chosen=chosen).filter(chosen__published=True)
    assert can_compile_query(rows.query, sql_only=True)
    assert not can_compile_query(rows.select_related("chosen").query, sql_only=True)


@isolate_apps("tests")
def test_inherited_reverse_one_to_one_requires_an_unmodified_descriptor(monkeypatch):
    class Account(models.Model):
        class Meta:
            app_label = "tests"

    class Employee(Account):
        class Meta:
            app_label = "tests"

    class Detail(models.Model):
        owner = models.OneToOneField(Account, related_name="detail", on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    query = Employee.objects.select_related("detail").query
    assert can_compile_query(query)
    monkeypatch.setattr(Employee, "detail", property(_unreachable))
    assert not can_compile_query(query)


def test_direct_filtered_alias_will_not_invoke_an_application_setter(monkeypatch):
    published = FilteredRelation("posts", condition=Q(posts__published=True))
    query = Author.objects.annotate(chosen=published).select_related("chosen").query
    assert _can_build(Author, query.select_related, query.max_depth, query._filtered_relations)
    monkeypatch.setattr(Author, "chosen", property(_unreachable, _unreachable), raising=False)
    assert not _can_build(Author, query.select_related, query.max_depth, query._filtered_relations)
