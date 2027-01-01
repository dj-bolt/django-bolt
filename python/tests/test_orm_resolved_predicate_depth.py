"""Deep WHERE trees, shared operands and worker-owned predicates."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Count, F, Q
from django.db.models.sql import DeleteQuery
from django.db.models.sql.where import WhereNode

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement

from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def alternating(depth, *, field="rank", right=False):
    condition = Q(**{field: 0})
    for index in range(1, depth + 1):
        term = Q(**{field: index})
        left, other = (term, condition) if right else (condition, term)
        condition = (left | other) if index % 2 else (left & other)
        if index % 11 == 0:
            condition = ~condition
    return condition


@pytest.mark.parametrize("depth", [63, 64, 128])
@pytest.mark.parametrize("right", [False, True])
def test_deep_predicates_preserve_parentheses_and_bind_order(postgres, depth, right):
    condition = alternating(depth, right=right)
    query = Item.objects.filter(condition).values("uid").query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected


def test_deep_having_and_where_preserve_binding_order(postgres):
    query = (
        Item.objects.values("label")
        .annotate(n=Count("uid"))
        .filter(alternating(76, field="n"), live=True)
        .order_by("n")
        .query
    )
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected


@pytest.mark.parametrize("empty", [True, False])
def test_constants_short_circuit_after_a_deep_branch(postgres, empty):
    impossible = Q(pk__in=[])
    branch = alternating(88)
    condition = (branch & impossible) if empty else (branch | ~impossible)
    query = Item.objects.filter(condition).query
    stock = query.clone().get_compiler(connection=postgres)
    compiled = query.get_compiler(connection=postgres)
    if empty:
        with pytest.raises(EmptyResultSet):
            stock.as_sql()
        with pytest.raises(EmptyResultSet):
            compile_statement(compiled)
    else:
        assert compile_statement(compiled) == stock.as_sql()


def test_repeated_subtree_binds_twice_but_a_back_edge_is_declined(postgres):
    # A single-table DELETE consumes the original tree without recursively
    # cloning a malformed node before the renderer can check the cycle.
    query = Item.objects.filter(rank=1).query.chain(DeleteQuery)
    branch = WhereNode([*query.where.children], connector="OR", negated=True)
    query.where.children[:] = [branch, branch]
    expected = query.get_compiler(connection=postgres).as_sql()
    assert compile_statement(query.get_compiler(connection=postgres)) == expected
    branch.children.append(query.where)
    try:
        assert compile_statement(query.get_compiler(connection=postgres)) is None
    finally:
        branch.children.pop()


@pytest.mark.parametrize("constant", ["empty", "full", "blank"])
def test_worker_conditions_skip_unreachable_callbacks(postgres, constant):
    calls = []

    class Logged(models.Lookup):
        lookup_name = "logged"

        def as_postgresql(self, compiler, connection):
            name = self.rhs.value if isinstance(self.rhs, models.Value) else self.rhs
            calls.append(name)
            if name == "empty":
                raise EmptyResultSet
            if name == "full":
                raise FullResultSet
            if name == "blank":
                return "", []
            return "%s = 1", (len(name),)

    def leaf(name):
        return Q(Logged(F("label"), name))

    first, second = leaf(constant), leaf("unreachable")
    group = (first & second) if constant == "empty" else (first | second)
    condition = (~group & leaf("tail")) if constant == "empty" else (~group | leaf("tail"))
    query = Item.objects.filter(condition).values("uid").query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert calls == [constant, "tail"]
    calls.clear()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler, extensions=True) == expected
    assert calls == [constant, "tail"]
