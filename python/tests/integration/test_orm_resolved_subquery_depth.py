"""Execute deep resolved SQL and compare its rows with Django's PostgreSQL compiler."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_orm_resolved_subquery_depth import nested_select


@pytest.mark.postgres
def test_deep_selects_preserve_postgres_rows(postgres_database, monkeypatch):
    import psycopg  # noqa: PLC0415

    monkeypatch.setattr(_orm_native, "enabled", True)
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    rows = """
        WITH "orm_differential_item" ("item key", "rank") AS (
            VALUES (1, 2), (2, 0), (3, 2), (4, 4), (5, -4)
        )
    """
    with psycopg.connect(**postgres_database) as connection:
        for kind in ("exists", "in", "scalar", "union", "mixed"):
            stock = nested_select(kind, 36).get_compiler(connection=wrapper)
            native = nested_select(kind, 36).get_compiler(connection=wrapper)
            sql, params = stock.as_sql()
            expected = connection.execute(rows + sql, params).fetchall()
            assert expected
            sql, params = compile_statement(native)
            assert connection.execute(rows + sql, params).fetchall() == expected
