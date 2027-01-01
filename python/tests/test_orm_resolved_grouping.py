"""Compare grouped and hidden selections with Django's PostgreSQL compiler."""

from __future__ import annotations

import asyncio
import threading

import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import BooleanField, Case, Count, ExpressionWrapper, F, Q, Sum, Value, When

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement, render

from .test_orm_differential import Item
from .test_orm_resolved import check


@pytest.fixture(autouse=True)
def enable_native(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)


@pytest.mark.asyncio
async def test_loop_does_not_inspect_a_replacement_feature_object(monkeypatch):
    class CustomFeatures:
        def __getattribute__(self, name):
            raise AssertionError(f"Inspected custom backend features on the loop: {name}")

    db = DatabaseWrapper({"OPTIONS": {}})
    query = Item.objects.values("live").annotate(n=Count("pk")).query

    def compile_query():
        return compile_statement(query.clone().get_compiler(connection=db))

    expected = query.clone().get_compiler(connection=db).as_sql()
    assert compile_query() == expected
    with monkeypatch.context() as patch:
        patch.setattr(db, "features", CustomFeatures())
        assert compile_query() is None
    assert compile_query() == expected
    assert db.connection is None


@pytest.mark.parametrize("ordering", [("-size",), ("owner__rank",), ("live", "-size")])
@pytest.mark.parametrize("having", [None, Q(n__gt=1), Q(n__gt=1) | Q(rank=3)])
def test_grouping_includes_hidden_distinct_default_ordering(monkeypatch, ordering, having):
    monkeypatch.setattr(Item._meta, "ordering", ordering)
    rows = Item.objects.values("live").annotate(n=Count("pk")).distinct()
    if having is not None:
        rows = rows.filter(having)
    check(rows)
    check(rows.order_by())


@pytest.mark.parametrize(
    "metric",
    [
        Sum("size", filter=Q(live=True)),
        Case(When(size=3, then=1), default=0),
        ExpressionWrapper(Q(rank=1), output_field=BooleanField()),
    ],
)
@pytest.mark.parametrize("order", ["-hidden", F("hidden").desc()])
def test_reused_annotation_retains_distinct_projection_and_parameter_order(metric, order):
    rows = Item.objects.values("live").alias(hidden=metric).annotate(visible=F("hidden"), n=Count("pk"))
    check(rows.distinct().order_by(order))
    check(rows.values("live", "n").order_by(order))


@pytest.mark.parametrize("expr", [F("size"), Count("pk"), Value(1)])
@pytest.mark.parametrize("order", [(), ("-",), (F(""),)])
def test_empty_alias_is_preserved_only_in_selection_metadata(expr, order):
    check(Item.objects.values(**{"": expr}).order_by(*order))
    check(Item.objects.values(**{"": expr}).annotate(n=Count("pk")).order_by(*order))


def test_empty_order_string_preserves_django_error_for_an_empty_alias():
    query = Item.objects.values(**{"": F("size")}).order_by("").query
    db = DatabaseWrapper({"OPTIONS": {}})
    with pytest.raises(IndexError) as expected:
        query.clone().get_compiler(connection=db).as_sql()
    with pytest.raises(IndexError) as actual:
        compile_statement(query.clone().get_compiler(connection=db))
    assert actual.value.args == expected.value.args


@pytest.mark.parametrize(
    ("owner", "metric"),
    [
        (Sum, Sum("size", filter=Q(live=True))),
        (Case, Case(When(rank=1, then=F("size")), default=0)),
        (Value, Case(When(rank=1, then=F("size")), default=0)),
        (ArrayAgg, ArrayAgg("size")),
        (Case, ArrayAgg(Case(When(rank=1, then=F("size")), default=0))),
    ],
)
def test_hidden_annotation_ordering_respects_custom_copy_on_the_worker(monkeypatch, owner, metric):
    query = Item.objects.values("live").alias(hidden=metric).order_by("hidden").query
    db = DatabaseWrapper({"OPTIONS": {}})
    original = owner.copy
    calls = []

    def observe(expr):
        calls.append(threading.get_ident())
        return original(expr)

    monkeypatch.setattr(owner, "copy", observe)
    expected = query.clone().get_compiler(connection=db).as_sql()
    expected_calls = len(calls)
    assert expected_calls
    calls.clear()

    async def compile_query():
        compiler = query.clone().get_compiler(connection=db)
        sql = compile_statement(compiler)
        return sql if sql is not None else await asyncio.to_thread(render, compiler)

    assert asyncio.run(compile_query()) == expected
    assert len(calls) == expected_calls
    assert threading.get_ident() not in calls
