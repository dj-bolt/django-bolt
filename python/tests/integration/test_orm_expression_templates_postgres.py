"""A custom EXISTS template may invert the predicate of a real PostgreSQL query."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_orm_differential import Item
from tests.test_orm_expression_templates import expressions


@pytest.mark.postgres
@pytest.mark.parametrize("client_binding", [False, True])
def test_custom_exists_selects_the_complement(postgres_database, monkeypatch, client_binding):
    import psycopg  # noqa: PLC0415

    monkeypatch.setattr(_orm_native, "enabled", True)
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    rows = """
        WITH "orm_differential_item" ("item key", "rank") AS (
            VALUES (1, 1), (2, 2), (3, 3), (4, 4)
        )
    """

    def compiler(filtered):
        exprs = expressions()
        qs = Item.objects.order_by("uid")
        qs = qs.filter(exprs["inverse"]).values("uid") if filtered else qs.annotate(**exprs).values("uid", *exprs)
        return qs.query.get_compiler(connection=wrapper)

    factory = psycopg.ClientCursor if client_binding else psycopg.Cursor
    with psycopg.connect(**postgres_database, cursor_factory=factory) as db:
        for filtered in (True, False):
            sql, params = compiler(filtered).as_sql()
            expected = db.execute(rows + sql, params).fetchall()
            if filtered:
                assert expected == [(1,), (2,)]
            else:
                assert expected == [
                    (1, -1, -7, True, [0], 101),
                    (2, -1, -7, True, [0], 201),
                    (3, 3, 3, False, [0, 3], 201),
                    (4, 4, 4, False, [0, 4], 401),
                ]
            sql, params = compile_statement(compiler(filtered))
            assert db.execute(rows + sql, params).fetchall() == expected
