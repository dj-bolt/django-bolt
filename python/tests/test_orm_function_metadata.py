"""Class and instance SQL attributes cannot execute before a guarded decline."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models.functions import Lower

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres


@pytest.mark.parametrize("owner", [Lower, models.Func])
@pytest.mark.parametrize("name", ["function", "arg_joiner", "template", "extra", "source_expressions"])
def test_late_function_descriptor_stays_unbound_before_render(postgres, monkeypatch, owner, name):
    class Unexpected:
        def __get__(self, obj, cls):
            raise AssertionError("SQL metadata was read through a custom descriptor.")

        def __set__(self, obj, value):
            raise AssertionError("The application object was changed.")

    query = Item.objects.annotate(text=Lower("label")).values("text").query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, Unexpected(), raising=False)
        assert compile_statement(query.get_compiler(connection=postgres)) is None
    assert compile_statement(query.get_compiler(connection=postgres)) == expected


@pytest.mark.parametrize("name", ["template", "function", "arg_joiner"])
def test_instance_sql_replacement_does_not_use_the_class_template(postgres, name):
    query = Item.objects.annotate(text=Lower("label")).values("text").query
    setattr(query.annotations["text"], name, "custom")
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("cls", [models.Variance, models.StdDev])
@pytest.mark.parametrize("sample", [False, True])
def test_instance_statistic_function_keeps_the_selected_variant(postgres, cls, sample):
    query = Item.objects.order_by().values("live").annotate(score=cls("size", sample=sample)).query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected
    query.annotations["score"].function = "custom"
    assert compile_statement(query.get_compiler(connection=postgres)) is None
