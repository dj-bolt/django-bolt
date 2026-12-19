"""Overridden field lookup factories are dormant when projecting a column."""

from __future__ import annotations

import asyncio
from functools import partial

import pytest
from django.db import models
from django.db.models.sql import InsertQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_nested, _orm_resolved
from django_bolt._orm_eligibility import can_compile

from . import test_orm_inspection as inspection

postgres = inspection.postgres
inspected = inspection.inspected


@pytest.fixture
def custom():
    events = []

    class Compare(models.Lookup):
        def __init__(self, name, *args):
            super().__init__(*args)
            self.name = name

        def as_postgresql(self, compiler, connection):
            events.append(("compare", self.name))
            lhs, left = self.process_lhs(compiler, connection)
            rhs, right = self.process_rhs(compiler, connection)
            return f"{lhs} = {rhs}", (*left, *right)

    class Fold(models.Transform):
        def __init__(self, name, *args):
            super().__init__(*args)
            self.name = name

        def as_postgresql(self, compiler, connection):
            events.append(("fold", self.name))
            sql, params = compiler.compile(self.lhs)
            return f"LOWER({sql})", params

    class Field(models.TextField):
        def get_lookup(self, name):
            events.append(("get_lookup", name))
            return partial(Compare, name) if name.startswith("compare_") else super().get_lookup(name)

        def get_transform(self, name):
            events.append(("get_transform", name))
            return partial(Fold, name) if name.startswith("fold_") else super().get_transform(name)

    with isolate_apps("tests"):

        class Document(models.Model):
            title = Field()
            other = models.TextField()

            class Meta:
                app_label = "tests"

        yield Document, events


@pytest.mark.parametrize("explicit", [False, True])
def test_selecting_a_column_does_not_consult_lookup_factories(custom, postgres, monkeypatch, explicit):
    model, events = custom
    rows = model.objects.values("title") if explicit else model.objects.all()
    expected = rows.query.clone().get_compiler(connection=postgres).as_sql()

    def unexpected(self, name):
        raise AssertionError("Reading a column consulted the field's lookup registry")

    cls = type(model._meta.get_field("title"))
    monkeypatch.setattr(cls, "get_lookup", unexpected)
    monkeypatch.setattr(cls, "get_transform", unexpected)
    compiler = rows.query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) == expected
    assert events == []
    assert postgres.connection is None


@pytest.mark.parametrize("path", ["compare_a", "fold_a", "fold_a__compare_b", "fold_a__fold_b"])
def test_custom_field_sql_inspection_keeps_resolved_predicates(custom, postgres, inspected, path):
    model, events = custom
    query = model.objects.filter(**{f"title__{path}": 3}).query
    events.clear()
    expected = _orm_nested.PARAMETERS[0](query.clone())
    callbacks = events.copy()
    assert callbacks and all(event in ("compare", "fold") for event, _ in callbacks)
    events.clear()
    compiler = query.get_compiler(connection=postgres)

    async def check_loop():
        assert not can_compile(compiler)
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None

    asyncio.run(check_loop())
    assert not events
    assert query.sql_with_params() == expected
    assert str(query) == expected[0] % expected[1]
    assert events == callbacks * 2
    assert inspected == [("default", postgres, expected)] * 2
    assert postgres.connection is None


@pytest.mark.parametrize("kind", ["ordering", "expression", "distinct", "insert", "case"])
def test_projection_does_not_authorize_late_transforms_or_inserts(custom, postgres, kind):
    model, events = custom
    path = "title__fold_a"
    if kind == "ordering":
        query = model.objects.order_by(path).query
    elif kind == "expression":
        query = model.objects.order_by(models.F(path).desc()).query
    elif kind == "distinct":
        query = model.objects.distinct(path).query
    else:
        query = InsertQuery(model)
        name = "title" if kind == "insert" else "other"
        value = "x" if kind == "insert" else models.Case(models.When(title__compare_a="x", then=models.Value("y")))
        query.insert_values([model._meta.get_field(name)], [model(**{name: value})])
    events.clear()
    compiler = query.get_compiler(connection=postgres)
    assert not can_compile(compiler)
    assert _orm_resolved.compile_statement(compiler) is None
    assert events == []


@pytest.mark.parametrize("hook", ["get_lookup", "get_transform"])
def test_late_descriptor_replacement_cannot_enter_preview(custom, postgres, monkeypatch, hook):
    model, events = custom
    compiler = model.objects.filter(title__compare_a=3).query.get_compiler(connection=postgres)
    events.clear()

    def unexpected(self):
        raise AssertionError("Preview invoked a replacement descriptor")

    monkeypatch.setattr(type(model._meta.get_field("title")), hook, property(unexpected))
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert events == []
