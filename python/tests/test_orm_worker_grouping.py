"""Django's grouping and ordering operations can call code on application values."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models import Case, Count, Value, When
from django.db.models.functions import Lower

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres


@pytest.mark.parametrize("mode", ["order", "group", "distinct"])
@pytest.mark.parametrize("failure", [None, "hash", "compare"])
def test_custom_parameter_comparisons_run_once_on_the_worker(postgres, mode, failure):
    calls = []

    class Parameter:
        def __hash__(self):
            calls.append("hash")
            if failure == "hash":
                raise ValueError("hash failed")
            return 1

        def __eq__(self, other):
            calls.append("compare")
            if failure == "compare":
                raise ValueError("comparison failed")
            return isinstance(other, Parameter)

    class Measure(models.Func):
        output_field = models.IntegerField()

        def as_sql(self, compiler, connection):
            calls.append("sql")
            return "LENGTH(%s)", (Parameter(),)

    def render(native):
        qs = Item.objects
        if mode == "order":
            qs = qs.order_by(Measure(), Measure().desc())
        elif mode == "group":
            qs = qs.values("label").annotate(count=Count("pk")).order_by(Measure())
        else:
            qs = qs.annotate(one=Measure(Value(1))).values("one").distinct().order_by(Measure(Value(2)))
        compiler = qs.query.get_compiler(connection=postgres)
        calls.clear()
        try:
            sql, params = compile_statement(compiler, extensions=True) if native else compiler.as_sql()
        except ValueError as error:
            return error.args, calls.copy()
        return (sql, tuple(map(type, params))), calls.copy()

    expected = render(False)
    assert "sql" in expected[1] and "hash" in expected[1]
    assert render(True) == expected
    if failure == "hash":
        assert expected[0] == ("hash failed",)
    if failure == "compare" and mode != "group":
        assert expected[0] == ("comparison failed",)


@pytest.mark.parametrize("annotation", [True, False])
@pytest.mark.parametrize("collapse", [True, False])
@pytest.mark.parametrize("ordinals", [True, False])
def test_grouping_respects_lazy_values_and_backend_options(postgres, annotation, collapse, ordinals):
    calls = []
    postgres.features.allows_group_by_select_index = ordinals
    postgres.features.allows_group_by_selected_pks = collapse

    class Lazy:
        def __str__(self):
            calls.append("text")
            return "blue"

        def __hash__(self):
            calls.append("hash")
            return 17

    def render(native):
        qs = Item.objects.values("rank").annotate(count=Count("pk"))
        if annotation:
            qs = qs.annotate(tag=Lower(Value(Lazy(), output_field=models.CharField())))
        else:
            qs = qs.order_by(Case(When(label=Lazy(), then=1), default=0))
        compiler = qs.query.get_compiler(connection=postgres)
        calls.clear()
        result = compile_statement(compiler, extensions=True) if native else compiler.as_sql()
        return result, calls.copy()

    expected = render(False)
    assert "text" in expected[1]
    assert render(True) == expected
    assert postgres.connection is None
