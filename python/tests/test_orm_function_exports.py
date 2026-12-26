"""Exercise Django's public function exports so new releases expose missing renderers."""

from __future__ import annotations

from datetime import UTC, datetime

import django
import pytest
from django.contrib.postgres.aggregates import general, statistics
from django.db import models
from django.db.models import Q, Value, aggregates
from django.db.models import functions as fn
from django.utils import deprecation

from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres


def expression(name):
    cls = getattr(fn, name)
    if name == "JSONObject":
        return cls(key="uid", text="label")
    if name == "Replace":
        return cls("label", Value("x"), Value("y"), output_field=models.TextField())
    if name.startswith(("Extract", "Trunc")):
        stamp = Value(datetime(2025, 9, 30, 23, 59, 30, tzinfo=UTC))
        return cls(stamp, "day") if name in ("Extract", "Trunc") else cls(stamp)
    if cls.__module__.endswith(".window"):
        params = {
            "FirstValue": ("rank",),
            "LastValue": ("rank",),
            "Lag": ("rank", 1),
            "Lead": ("rank", 1),
            "NthValue": ("rank", 2),
            "Ntile": (3,),
        }
        return models.Window(cls(*params.get(name, ())), order_by="uid", partition_by="live")
    if name in {"Pi", "Random", "Now", "UUID4", "UUID7"}:
        return cls()
    params = {
        "Cast": ("size", models.TextField()),
        "Coalesce": ("size", Value(0)),
        "Collate": ("label", "C"),
        "Greatest": ("size", Value(8)),
        "Least": ("size", Value(2)),
        "NullIf": ("size", Value(0)),
        "JSONArray": ("size", "label"),
        "ATan2": ("weight", Value(2.0)),
        "Log": (Value(2.0), "weight"),
        "Mod": ("weight", Value(3.0)),
        "Power": ("weight", Value(2.0)),
        "Round": ("weight", 2),
        "Chr": (Value(65),),
        "Concat": ("label", "label"),
        "ConcatPair": ("label", "label"),
        "Left": ("label", 2),
        "Right": ("label", 2),
        "LPad": ("label", 6, Value("x")),
        "RPad": ("label", 6, Value("x")),
        "Repeat": ("label", 2),
        "StrIndex": ("label", Value("a")),
        "Substr": ("label", 2, 3),
    }
    field = "label" if cls.__module__.endswith(".text") else "weight"
    return cls(*params.get(name, (field,)))


@pytest.mark.parametrize("name", fn.__all__)
def test_exported_functions_in_projection_and_ordering(postgres, name):
    qs = Item.objects.annotate(metric=expression(name)).filter(metric__isnull=False)
    functions.check(postgres, qs.values("uid", "metric").order_by("metric", "uid"))
    functions.check(postgres, Item.objects.values("uid").order_by(expression(name).desc(nulls_last=True)))


def aggregate(module, name):
    cls = getattr(module, name)
    where = Q(rank__gt=2)
    if module is statistics:
        return cls("weight", "size", filter=where)
    if name == "Aggregate":
        return cls("size", function="SUM", filter=where)
    if name == "StringAgg":
        if django.VERSION < (6, 0):
            return cls("label", "|", filter=where)
        if module is general:
            with pytest.warns(deprecation.RemovedInDjango2028Warning, match="PostgreSQL specific StringAgg"):
                return cls("label", Value("|"), filter=where)
        return cls("label", Value("|"), filter=where)
    if name in ("BitAnd", "BitOr", "BitXor") and module is general and django.VERSION >= (6, 1):
        with pytest.warns(deprecation.RemovedInDjango2028Warning, match="PostgreSQL-specific"):
            return cls("size", filter=where)
    return cls("live" if name in ("BoolAnd", "BoolOr") else "size", filter=where)


@pytest.mark.parametrize(
    ("module", "name"),
    [
        pytest.param(module, name, id=f"{module.__name__.split('.')[-1]}-{name}")
        for module in (aggregates, general, statistics)
        for name in module.__all__
        # This base has neither its own SQL function nor a function keyword.
        if getattr(module, name) is not statistics.StatAggregate
    ],
)
def test_concrete_aggregate_exports_in_groups(postgres, module, name):
    query = Item.objects.values("rank").annotate(metric=aggregate(module, name)).order_by("metric")
    functions.check(postgres, query)
