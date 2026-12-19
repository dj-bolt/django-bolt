"""Expression-level parameter types remain observable via SQLCompiler.select."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q, Value
from django.db.models.expressions import RawSQL
from django.db.models.lookups import Exact, IsNull

from django_bolt import _orm_native, _orm_resolved


class Line(models.Model):
    label = models.CharField(max_length=30)
    data = models.JSONField(null=True)
    units = models.IntegerField()

    class Meta:
        app_label = "select_params"


@pytest.mark.parametrize(
    "expression",
    [
        F("units"),
        F("data__item"),
        Value(2),
        Value(None, models.IntegerField()),
        models.Count("id"),
        models.Count("id", filter=Q(units__gt=1)),
        models.Max("units"),
        models.functions.Lower("label"),
        models.functions.Cast("units", models.TextField()),
        models.functions.JSONArray("id", "units"),
        Q(units__gt=3),
        Q(pk__in=[]),
        ~Q(pk__in=[]),
        Exact(F("units"), 2),
        IsNull(F("data"), False),
        F("units") + 1,
        models.ExpressionWrapper(F("units") + 1, output_field=models.IntegerField()),
        models.Case(models.When(units=1, then=Value("low")), default=Value("high")),
        models.ExpressionWrapper(F("data__item"), output_field=models.JSONField()),
        RawSQL("upper(%s)", ["a"]),
        RawSQL("upper(%s)", ("b",)),
    ],
)
def test_expression_parameter_containers(monkeypatch, expression):
    monkeypatch.setattr(_orm_native, "enabled", True)
    postgres = DatabaseWrapper({"OPTIONS": {}})
    postgres.pg_version = 160000
    query = Line.objects.annotate(result=expression).values("result").query
    compiler = query.clone().get_compiler(connection=postgres)
    control = query.clone().get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) == control.as_sql()
    assert compiler.select == control.select
    for (_, (_, bound), _), (_, (_, expected), _) in zip(compiler.select, control.select, strict=True):
        assert type(bound) is type(expected)
    assert postgres.connection is None
