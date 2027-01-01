"""Application lookups keep their SQL hooks on the invoking Django worker."""

from __future__ import annotations

import asyncio

import pytest
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db import connections, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q
from django.db.models.lookups import Exact
from django.db.models.sql.subqueries import AggregateQuery

from django_bolt import _orm_native, _orm_resolved

from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


class Matches(models.Lookup):
    lookup_name = "matches"

    @property
    def needle(self):
        return self.rhs.value if isinstance(self.rhs, models.Value) else self.rhs

    def as_sql(self, compiler, connection):
        raise AssertionError("The backend-specific hook takes precedence.")

    def as_postgresql(self, compiler, connection):
        assert compiler.connection is connection
        assert compiler.col_count == 1
        column, params = compiler.compile(self.lhs)
        if self.needle == "empty":
            raise EmptyResultSet
        if self.needle == "full":
            raise FullResultSet
        return f"LOWER({column}) = LOWER(%s)", (*params, self.needle)


class Initial(models.Transform):
    function = "LEFT"
    template = "%(function)s(%(expressions)s, 1)"


@pytest.mark.parametrize(
    "condition",
    [
        Matches(F("label"), "blue"),
        Matches(F("label"), "a") | Matches(F("label"), "b"),
        Q(Matches(F("label"), "a")) & ~Q(Matches(F("label"), "b")),
        Q(Matches(F("label"), "empty")) | Q(Matches(F("label"), "b")),
        Q(Matches(F("label"), "full")) & Q(Matches(F("label"), "b")),
        Exact(Initial(F("label")), "a"),
    ],
)
def test_worker_extensions_match_stock_sql_and_hydration(postgres, condition):
    qs = Item.objects.filter(condition).values("label").order_by("uid")
    original = qs.query
    stock = original.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    compiled = original.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiled) is None
    assert _orm_resolved.compile_statement(compiled, extensions=True) == expected
    assert compiled.where is original.where
    assert compiled.select == stock.select
    assert compiled.annotation_col_map == stock.annotation_col_map
    assert compiled.col_count == stock.col_count
    assert postgres.connection is None


def test_hook_is_never_called_on_loop_or_speculative_decline(postgres):
    records = []

    class Custom(Matches):
        def as_postgresql(self, compiler, connection):
            records.append(self.needle)
            raise ValueError("stop")

    qs = Item.objects.filter(Custom(F("label"), "blue")).values("uid")
    compiled = qs.query.get_compiler(connection=postgres)

    async def attempt():
        return _orm_resolved.compile_statement(compiled, extensions=True)

    assert asyncio.run(attempt()) is None
    combined = qs.union(qs).query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(combined, extensions=True) is None
    assert records == []
    with pytest.raises(ValueError, match="stop"):
        _orm_resolved.compile_statement(compiled, extensions=True)
    assert records == ["blue"]


@pytest.mark.parametrize("form", ["mixed", "in", "exists", "correlated", "nested"])
def test_mixed_lookup_keeps_the_enclosing_compiler_and_parameter_order(postgres, form):
    calls = []

    class Recorded(Matches):
        def as_postgresql(self, compiler, connection):
            calls.append((compiler.query.subquery, compiler.col_count, compiler.where is compiler.query.where))
            return super().as_postgresql(compiler, connection)

    condition = ~Q(rank=1) & (Q(Recorded(F("label"), "blue")) | Q(size__gt=4))
    child = Item.objects.filter(condition).order_by().values("uid")
    if form == "mixed":
        qs = child
    elif form == "in":
        qs = Item.objects.filter(uid__in=child, size__lt=100)
    elif form == "exists":
        qs = Item.objects.filter(models.Exists(child), uid__gt=1)
    elif form == "correlated":
        qs = Item.objects.filter(models.Exists(child.filter(owner_id=models.OuterRef("pk"))), live=True)
    else:
        qs = Item.objects.filter(models.Exists(Item.objects.filter(owner_id__in=child)), rank__gt=2)
    original = qs.values("uid").order_by("uid").query
    control = original.clone().get_compiler(connection=postgres)
    expected = control.as_sql()
    assert calls == [(form != "mixed", 1, True)]
    calls.clear()
    compiled = original.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiled) is None
    assert _orm_resolved.compile_statement(compiled, extensions=True) == expected
    assert compiled.where is original.where
    assert calls == [(form != "mixed", 1, True)]


def test_empty_predicate_preview_cannot_skip_an_earlier_custom_hook(postgres):
    calls = []

    class Recorded(Matches):
        def as_postgresql(self, compiler, connection):
            calls.append(self.needle)
            return super().as_postgresql(compiler, connection)

    query = Item.objects.filter(Recorded(F("label"), "one")).filter(pk__in=[]).values("uid").query
    compiler = query.get_compiler(connection=postgres)
    with pytest.raises(EmptyResultSet):
        if _orm_resolved.compile_statement(compiler, extensions=True) is None:
            compiler.as_sql()
    assert calls == ["one"]


@pytest.mark.parametrize("per_model", [True, False])
def test_grouping_extension_runs_on_the_owner_once(postgres, monkeypatch, per_model):
    calls = []

    def allow(model):
        calls.append(model)
        return per_model

    monkeypatch.setattr(postgres.features, "allows_group_by_selected_pks_on_model", allow)
    query = Item.objects.order_by().annotate(highest=models.Max("size")).query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    expected_calls = calls.copy()
    assert expected_calls
    calls.clear()
    compiler = query.get_compiler(connection=postgres)

    async def attempt():
        return _orm_resolved.compile_statement(compiler)

    assert asyncio.run(attempt()) is None
    assert calls == []
    assert _orm_resolved.compile_statement(compiler) == expected
    assert calls == expected_calls


@pytest.mark.parametrize("mode", ["select", "group", "aggregate", "aggregate_inner"])
def test_mixed_application_hooks_see_their_own_select_context(postgres, mode):

    events = []

    class Lower(models.Func):
        function = "LOWER"
        output_field = models.CharField()

        def as_postgresql(self, compiler, connection):
            events.append(("select", type(compiler).__name__, compiler.select is None))
            return super().as_sql(compiler, connection)

    class Filter(Matches):
        def as_postgresql(self, compiler, connection):
            events.append(("where", type(compiler).__name__, compiler.where is compiler.query.where))
            return super().as_postgresql(compiler, connection)

    class Total(models.Count):
        def as_postgresql(self, compiler, connection):
            events.append(("summary", type(compiler).__name__, compiler.select is None))
            return super().as_sql(compiler, connection)

    qs = Item.objects.filter(Filter(F("label"), "blue"), rank__gt=2).order_by()
    if mode == "group":
        qs = qs.values("live").annotate(lower=models.Max(Lower("label"))).values("lower")
    else:
        qs = qs.annotate(lower=Lower("label")).values("lower")
    query = qs.query
    if mode.startswith("aggregate"):
        query.subquery = True
        query = AggregateQuery(Item, query)
        query.annotations = {"total": (Total if mode == "aggregate" else models.Count)("*")}
    alias = "lookup_and_projection"
    connections[alias] = postgres
    try:
        control = query.clone().get_compiler(using=alias)
        expected = control.as_sql()
        seen = events.copy()
        events.clear()
        compiler = query.clone().get_compiler(using=alias)
        assert _orm_resolved.compile_statement(compiler) is None
        assert not events
        assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
        assert events == seen
        assert events[-2:] == [("select", "SQLCompiler", True), ("where", "SQLCompiler", True)]
        assert compiler.col_count == control.col_count
        assert compiler.select == control.select
    finally:
        del connections[alias]
