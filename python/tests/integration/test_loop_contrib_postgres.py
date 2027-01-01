"""Django's PostgreSQL expressions on the resolved read compiler path."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.contrib.postgres.aggregates import BoolAnd, BoolOr, Corr, CovarPop, JSONBAgg, RegrCount
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.fields.array import IndexTransform
from django.contrib.postgres.lookups import TrigramSimilar
from django.contrib.postgres.search import TrigramDistance, TrigramSimilarity
from django.db.models import F, IntegerField, Q, Value
from django.db.models.functions import Coalesce

from django_bolt import BoltAPI
from django_bolt._orm_eligibility import can_compile, can_compile_query, safe_value

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


class UnexpectedHook:
    def __get__(self, instance, owner):
        raise AssertionError("eligibility must not bind a PostgreSQL hook")


def test_resolved_postgres_aggregates_use_native_compiler_on_loop(on_loop, monkeypatch):
    def aggregate():
        return pg._posts().aggregate(
            all_published=BoolAnd("published"),
            any_published=BoolOr("published"),
            pairs=RegrCount("id", "id", filter=Q(published=True)),
            correlation=Corr("id", "id"),
            covariance=CovarPop("id", "id", sample=True),
            titles=JSONBAgg("title", order_by="-id"),
        )

    expected = aggregate()
    assert expected == {
        "all_published": False,
        "any_published": True,
        "pairs": 2,
        "correlation": 1.0,
        "covariance": 1.0,
        "titles": ["Pools", "Lanes", "Loops"],
    }
    compiler = pg._posts().annotate(titles=JSONBAgg("title")).query.get_compiler(pg.ALIAS)
    assert can_compile(compiler)
    with monkeypatch.context() as patch:
        patch.setattr(JSONBAgg.output_field, "decoder", UnexpectedHook)
        assert not can_compile(compiler)
    api = BoltAPI()
    threads = []

    def custom_sql(self, compiler, connection):
        threads.append(threading.get_ident())
        return self.as_sql(compiler, connection)

    @api.get("/read")
    async def read():
        with trace_compilation() as compiled, django_calls() as calls:
            assert await sync_to_async(aggregate)() == expected
        assert [thread for name, thread in compiled if name == "SQLCompiler"] == [threading.get_ident()]
        assert not calls["SQLCompiler.as_sql"]
        with monkeypatch.context() as patch:
            patch.setattr(BoolAnd, "as_postgresql", custom_sql, raising=False)
            with django_calls() as calls:
                assert await sync_to_async(aggregate)() == expected
            assert not calls["SQLCompiler.as_sql"]
        assert threads and threading.get_ident() not in threads
        return {"ok": True}

    check(api)


def test_postgres_array_lookups_and_transforms_on_loop(on_loop, monkeypatch):
    def arrays():
        return (
            pg._posts()
            .annotate(nums=Coalesce(Value([3, 5], output_field=ArrayField(IntegerField())), Value(None)))
            .filter(nums=[3, 5], nums__contains=[3], nums__contained_by=[3, 5, 7], nums__overlap=[5], nums__in=[[3, 5]])
            .order_by("id")
            .values_list(F("nums__0"), F("nums__1_2"), F("nums__len"))
        )

    expected = list(arrays())
    assert expected == [(3, [5], 2)] * 3
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with trace_compilation() as compiled, django_calls() as calls:
            assert await sync_to_async(list)(arrays()) == expected
        assert [thread for name, thread in compiled if name == "SQLCompiler"] == [threading.get_ident()]
        assert not calls["SQLCompiler.as_sql"]
        return {"ok": True}

    check(api)
    compiler = arrays().query.get_compiler(pg.ALIAS)
    assert can_compile(compiler)
    monkeypatch.setattr(IndexTransform, "base_field", UnexpectedHook(), raising=False)
    assert not can_compile(compiler)


def test_only_stock_trigram_nodes_can_compile_on_loop(on_loop, monkeypatch):
    # Compiling the query doesn't require installing the pg_trgm extension.
    query = (
        pg._posts()
        .annotate(score=TrigramSimilarity("title", "loop"), distance=TrigramDistance("title", "lanes"))
        .filter(TrigramSimilar(F("title"), "pool"))
        .query
    )
    compiler = query.get_compiler(pg.ALIAS)
    assert can_compile(compiler)
    assert not can_compile_query(query)
    assert not safe_value(query.annotations["score"])
    sql, params = compiler.as_sql()
    assert "SIMILARITY(" in sql and " <-> " in sql and " %% " in sql
    assert params == ("loop", "lanes", "pool")

    for cls, name in (
        (TrigramSimilar, "process_rhs"),
        (TrigramSimilarity, "function"),
        (TrigramSimilarity, "source_expressions"),
        (TrigramSimilarity, "convert_value"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(cls, name, UnexpectedHook(), raising=False)
            assert not can_compile(compiler)
        assert can_compile(compiler)
    score = query.annotations["score"]
    with monkeypatch.context() as patch:
        patch.setitem(score.extra, "template", "NULL")
        assert not can_compile(compiler)
    score.as_sql = lambda *_: ("NULL", ())
    assert not can_compile(compiler)
