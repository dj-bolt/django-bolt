"""Compare PostgreSQL rows for Django's XOR expansion and Bolt's parity SQL."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Q

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_orm_differential import Item


@pytest.mark.postgres
def test_xor_under_deep_filters_preserves_nullable_truth_table(postgres_database, monkeypatch):
    import psycopg  # noqa: PLC0415

    monkeypatch.setattr(_orm_native, "enabled", True)
    postgres = DatabaseWrapper({"OPTIONS": {}})
    rows = """
        WITH "orm_differential_item" ("item key", "rank", "live") AS (
            VALUES (1, 0, TRUE), (2, 0, FALSE), (3, 0, NULL),
                   (4, 1, TRUE), (5, 1, FALSE), (6, 1, NULL)
        )
    """
    pair = Q(live=True) ^ Q(rank=1)
    empty = Q(pk__in=[])
    with psycopg.connect(**postgres_database) as conn:
        for predicate in (pair, ~pair, pair ^ empty, pair ^ ~empty, ~(pair ^ Q(live__isnull=True))):
            # All rows survive each extra AND, and none match each extra OR.
            # This places the actual XOR below the former recursion boundary.
            for index in range(36):
                predicate = (predicate | Q(rank__lt=-index)) & Q(rank__gte=-index)
            query = Item.objects.filter(predicate).order_by("uid").values_list("uid").query
            sql, params = query.clone().get_compiler(connection=postgres).as_sql()
            expected = conn.execute(rows + sql, params).fetchall()
            assert 0 < len(expected) < 6
            sql, params = compile_statement(query.get_compiler(connection=postgres))
            assert conn.execute(rows + sql, params).fetchall() == expected
