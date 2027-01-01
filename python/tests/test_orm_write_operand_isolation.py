"""Speculative write resolution must not relabel a user's other queries."""

from __future__ import annotations

import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import Coalesce
from django.db.models.sql import UpdateQuery

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_resolved_insert_operands import Source, Target, insert


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def reused_sql(rows, postgres):
    # The table is already present. Django reuses its first recorded alias
    # here, so a leaked U0 alias would fail rather than just change spelling.
    query = rows.extra(tables=[Source._meta.db_table]).query
    return query.get_compiler(connection=postgres).as_sql()


def operands(shape):
    first = Source.objects.filter(number__gt=1)
    second = Source.objects.filter(number__lt=0)
    projected = first.values("number")[:1]
    if shape == "query":
        result = {"number": projected.query}
    elif shape == "subquery":
        result = {"number": models.Subquery(projected)}
    elif shape == "case":
        result = {"number": models.Case(models.When(models.Exists(projected), then=projected), default=0)}
    elif shape == "negative":
        result = {"flag": ~models.Exists(projected)}
    elif shape == "coalesce":
        result = {"number": Coalesce(projected, models.Value(1), output_field=models.IntegerField())}
    elif shape == "array":
        result = {"numbers": ArraySubquery(projected)}
    elif shape == "union":
        result = {"number": first.values("number").union(second.values("number"))[:1]}
    else:
        result = {"number": projected}
    return (first, second), result


@pytest.mark.parametrize("shape", ["queryset", "query", "subquery", "case", "negative", "coalesce", "array", "union"])
@pytest.mark.parametrize("invalid", [False, True])
def test_scalar_insert_keeps_sibling_queries_reusable(postgres, shape, invalid):
    siblings, values = operands(shape)
    before = [reused_sql(rows, postgres) for rows in siblings]
    if invalid:
        # The earlier literal fails before Django gets to the scalar query.
        compiler = insert(postgres, [{"default_number": "bad", **values}])
        with pytest.raises(ValueError, match="default_number"):
            compile_statement(compiler)
    else:
        actual = compile_statement(insert(postgres, [values]))
        _, independent = operands(shape)
        assert actual == insert(postgres, [independent]).as_sql()
    assert [reused_sql(rows, postgres) for rows in siblings] == before
    assert all(rows._result_cache is None for rows in siblings)
    assert postgres.connection is None


def test_late_decline_does_not_change_query_aliases(postgres, monkeypatch):
    siblings, values = operands("queryset")
    before = reused_sql(siblings[0], postgres)
    # This column cannot be rendered by the native identifier guard.
    monkeypatch.setattr(Target._meta.get_field("flag"), "column", "percentage%")
    assert compile_statement(insert(postgres, [{**values, "flag": True}])) is None
    assert reused_sql(siblings[0], postgres) == before


def test_parent_update_failure_does_not_change_query_aliases(postgres):
    rows = Source.objects.filter(number__gt=1)
    before = reused_sql(rows, postgres)
    query = UpdateQuery(Target)
    query.values = [
        (Target._meta.get_field("default_number"), None, "bad"),
        (Target._meta.get_field("number"), None, models.Subquery(rows.values("number")[:1])),
    ]
    with pytest.raises(ValueError, match="default_number"):
        compile_statement(query.get_compiler(connection=postgres))
    assert reused_sql(rows, postgres) == before


@pytest.mark.parametrize("operand", ["f", "queryset", "subquery"])
def test_failed_insert_keeps_the_target_reusable(postgres, operand):
    rows = Source.objects.filter(number=2).values("number")[:1]
    value = {"f": models.F("id"), "queryset": rows, "subquery": models.Subquery(rows)}[operand]
    compiler = insert(postgres, [{"default_number": "bad", "number": value}])
    target = compiler.query
    aliases = target.alias_refcount.copy(), target.subq_aliases.copy()
    with pytest.raises(ValueError, match="default_number"):
        compile_statement(compiler)
    assert (target.alias_refcount, target.subq_aliases) == aliases

    obj = target.objs[0]
    obj.default_number, obj.number = 5, 9
    assert compile_statement(compiler) == insert(postgres, [{"default_number": 5, "number": 9}]).as_sql()
