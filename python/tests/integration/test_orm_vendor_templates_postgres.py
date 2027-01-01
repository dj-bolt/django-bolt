"""Compare actual rows and result types for PostgreSQL function overrides."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_orm_differential import Item
from tests.test_orm_vendor_templates import assignments


@pytest.mark.postgres
@pytest.mark.parametrize("client_binding", [True, False])
def test_vendor_functions_use_postgres_rules(postgres_database, client_binding, monkeypatch):
    import psycopg  # noqa: PLC0415

    monkeypatch.setattr(_orm_native, "enabled", True)
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    source = """
        WITH "orm_differential_item" ("rank", "weight", "label") AS (
            VALUES (1, 1.25::float8, 'abc'), (2, 4.0, 'za'), (3, 2.0, NULL)
        )
    """

    def compiler():
        exprs = assignments()
        qs = Item.objects.annotate(**exprs).order_by("rank").values(*exprs)
        return qs.query.get_compiler(connection=wrapper)

    factory = psycopg.ClientCursor if client_binding else psycopg.Cursor
    with psycopg.connect(**postgres_database, cursor_factory=factory) as db:
        wrapper.pg_version = db.info.server_version

        def run(stmt):
            sql, params = stmt
            with db.execute(source + sql, params) as cursor:
                return cursor.fetchall(), [(desc.name, desc.type_code) for desc in cursor.description]

        rows, columns = run(compiler().as_sql())
        assert [row[0] for row in rows] == [-5, 4, 3]
        assert [row[4:7] for row in rows] == [(1, "abc!", [1, 3]), (2, "za!", [2, 3]), (None, "!", [3, 3])]
        assert run(compile_statement(compiler())) == (rows, columns)
