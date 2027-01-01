"""A speculative worker preview must not execute application lookup hooks."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item


@pytest.mark.parametrize("hook", ["contains_aggregate", "contains_over_clause", "get_source_expressions"])
def test_dynamic_predicate_metadata_is_not_read_during_preview(monkeypatch, hook):
    monkeypatch.setattr(_orm_native, "enabled", True)
    calls = []

    class Custom(models.Lookup):
        lookup_name = "custom"

        def as_postgresql(self, compiler, connection):
            calls.append("sql")
            return "TRUE", ()

    condition = Q(Custom(F("label"), "alpha"))
    for i in range(40):
        condition = (condition & Q(rank=i)) | Q(rank=i + 1)
    query = Item.objects.filter(condition).query

    def metadata(lookup):
        calls.append(hook)
        return [] if hook == "get_source_expressions" else False

    monkeypatch.setattr(Custom, hook, metadata if hook == "get_source_expressions" else property(metadata))
    compiler = query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []


def test_where_inside_function_keeps_the_custom_lookup(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    postgres_wrapper = DatabaseWrapper({"OPTIONS": {}})

    class Custom(models.Lookup):
        lookup_name = "custom"

        def as_postgresql(self, compiler, connection):
            return "%s = 1", (1,)

    condition = Q(Custom(F("label"), "alpha"))
    for i in range(40):
        condition = (condition & Q(rank=i)) | Q(rank=i + 1)
    check = models.functions.Coalesce(condition, True, output_field=models.BooleanField())
    query = Item.objects.filter(check).query
    expected = query.clone().get_compiler(connection=postgres_wrapper).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres_wrapper), extensions=True) == expected


def test_lookup_for_a_transform_checks_the_live_source_hook(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    calls = []

    class Lower(models.Transform):
        function = "LOWER"

    query = Item.objects.filter(models.lookups.Exact(Lower(F("label")), "alpha")).query
    lookup = type(query.where.children[0])

    def sources(self):
        calls.append("sources")
        return [self.lhs, self.rhs]

    monkeypatch.setattr(lookup, "get_source_expressions", sources)
    compiler = query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []
