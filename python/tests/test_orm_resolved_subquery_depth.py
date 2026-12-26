"""Nested PostgreSQL SELECTs must preserve branches, aliases and parameter order."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db.models import Exists, Subquery

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_combinations as combinations
from tests.test_orm_differential import Item

postgres = combinations.postgres


def nested_select(kind, depth):
    rows = Item.objects.order_by()
    branch = rows.filter(rank=2).values("uid")
    for index in range(depth):
        other = rows.filter(rank__gte=-index).values("uid")
        if kind == "exists":
            branch = other.filter(Exists(branch))
        elif kind == "in":
            branch = other.filter(uid__in=branch)
        elif kind == "scalar":
            branch = other.filter(uid=Subquery(branch.order_by("uid")[:1]))
        elif kind == "union":
            branch = branch.union(other, all=index % 2 == 0)
        elif index % 3 == 0:
            branch = other.intersection(branch)
        elif index % 3 == 1:
            branch = branch.difference(rows.filter(rank__lt=-index).values("uid"))
        else:
            branch = other.union(branch, all=True)
        # A compound QuerySet can restore the model's default ordering.
        # Its "size" column isn't projected by the component SELECTs.
        if kind in {"union", "mixed"}:
            branch = branch.order_by()
    return branch.order_by("uid")[:3].query


@pytest.mark.parametrize("kind", ["exists", "in", "scalar", "union", "mixed"])
def test_selects_nested_beyond_thirty_two_levels(postgres, kind):
    query = nested_select(kind, 39)
    expected = nested_select(kind, 39).get_compiler(connection=postgres)
    sql = expected.as_sql()
    for _ in range(2):
        actual = query.get_compiler(connection=postgres)
        statement = compile_statement(actual)
        assert statement == sql
        assert list(map(type, statement[1])) == list(map(type, sql[1]))
        assert actual.col_count == expected.col_count
        assert actual.annotation_col_map == expected.annotation_col_map
        assert actual.has_extra_select == expected.has_extra_select
    assert postgres.connection is None


@pytest.mark.parametrize("empty", [True, False])
def test_sliced_compound_projection_does_not_mutate_shared_operand(postgres, empty):
    def build():
        source = Item.objects.filter(live=True).order_by()
        other = source.filter(rank__in=[] if empty else [3])
        query = source.union(other, source).values("owner__label").order_by("owner__label")[:2].query
        # Use the same Query twice on every Django version, including those
        # that clone the later components to clear ordering during union().
        first, second, _ = query.combined_queries
        query.combined_queries = first, second, first
        return query, source

    query, source = build()
    before = source.query.get_compiler(connection=postgres).as_sql()
    tables = {key: aliases.copy() for key, aliases in source.query.table_map.items()}
    expected = build()[0].get_compiler(connection=postgres).as_sql()
    for _ in range(2):
        assert compile_statement(query.get_compiler(connection=postgres)) == expected
        assert source.query.selected is None
        assert source.query.table_map == tables
        assert source.query.get_compiler(connection=postgres).as_sql() == before


def test_nested_empty_intersection_preserves_empty_result(postgres):
    rows = Item.objects.order_by().values("uid")
    branch = rows.filter(uid__in=[])
    for _ in range(36):
        branch = rows.intersection(branch).order_by()
    query = branch.query
    with pytest.raises(EmptyResultSet):
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(EmptyResultSet):
        compile_statement(query.get_compiler(connection=postgres))
