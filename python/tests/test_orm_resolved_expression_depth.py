"""Long wrapper and PostgreSQL JSON paths preserve Django's bound values."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.fields.json import KT, KeyTransform

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_resolved_json import Document


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.parametrize("params", [[30], (30,)])
def test_deep_expression_wrappers_forward_the_inner_parameter_object(postgres, params):
    output = models.IntegerField()
    expression = models.expressions.RawSQL("12 + %s", params, output_field=output)
    for _ in range(160):
        expression = models.ExpressionWrapper(expression, output_field=output)
    query = Document.objects.values(result=expression).query
    stock = query.clone().get_compiler(connection=postgres)
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) == stock.as_sql()
    assert compiler.select[0][1] == stock.select[0][1]
    assert compiler.select[0][1][1] is stock.select[0][1][1] is params


@pytest.mark.parametrize("case", ["projection", "filter", "has_key", "ordering"])
def test_long_json_paths_bind_each_occurrence_in_order(postgres, case):
    keys = ["000", "a_%'\\", "猫", *(["same"] * 160), "0", "-1", "leaf"]
    path = "__".join(("data", *keys))

    def build():
        rows = Document.objects
        if case == "projection":
            return rows.values(hit=models.F(path), text=KT(path))
        if case == "filter":
            return rows.filter(**{path + "__isnull": False})
        if case == "has_key":
            return rows.filter(data__has_key=models.F(path))
        return rows.order_by(path)

    stock = build().query.get_compiler(connection=postgres)
    expected = stock.as_sql()
    query = build().query
    for _ in range(2):
        compiler = query.get_compiler(connection=postgres)
        statement = compile_statement(compiler)
        assert statement == expected
        assert [pair for expr, pair, alias in compiler.select] == [pair for expr, pair, alias in stock.select]
        if case == "has_key":
            assert statement[1] == (keys[:-1], keys[-1])
        elif case == "projection":
            assert statement[1] == (keys, keys)
            assert statement[1][0] is not statement[1][1]
        else:
            assert statement[1] == (keys,)


@pytest.mark.parametrize("kind", ["wrapper", "json"])
@pytest.mark.parametrize("target", [0, 4, 9])
def test_cyclic_expression_chains_are_declined(postgres, kind, target):
    expression = models.F("data")
    for _ in range(10):
        if kind == "json":
            expression = KeyTransform("same", expression)
        else:
            expression = models.ExpressionWrapper(expression, output_field=models.JSONField())
    query = Document.objects.values(result=expression).query
    chain = [query.annotations["result"]]
    for _ in range(9):
        chain.append(chain[-1].get_source_expressions()[0])
    leaf = chain[-1].get_source_expressions()
    chain[-1].set_source_expressions([chain[target]])
    try:
        assert compile_statement(query.get_compiler(connection=postgres)) is None
    finally:
        chain[-1].set_source_expressions(leaf)
    stock = query.clone().get_compiler(connection=postgres)
    assert compile_statement(query.get_compiler(connection=postgres)) == stock.as_sql()
