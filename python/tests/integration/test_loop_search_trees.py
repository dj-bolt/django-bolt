"""Execute long PostgreSQL search expressions in both driver binding modes."""

from __future__ import annotations

import pytest
from django.contrib.postgres import search
from django.db import connections
from django.utils.safestring import SafeString

from django_bolt import BoltAPI
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("lexemes", [False, True] if hasattr(search, "Lexeme") else [False])
def test_long_search_returns_the_same_rows_as_django(on_loop, lexemes):
    def query():
        def term(value):
            if lexemes:
                return search.Lexeme(SafeString(value), prefix=0, invert=None)
            return search.SearchQuery(value, config="simple", invert=0)

        expression = term("loops")
        for index in range(80):
            expression |= term(f"absent{index}")
        vector = search.SearchVector("title", config="simple")
        return pg._posts().alias(words=vector).filter(words=expression).values_list("title", flat=True)

    statement = query().query.get_compiler(pg.ALIAS).as_sql()
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(*statement)
        expected = [title for (title,) in cursor.fetchall()]
    assert expected == ["Loops"]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = query()
        assert compile_statement(rows.query.get_compiler(pg.ALIAS)) == statement
        with django_calls() as calls:
            assert [row async for row in rows] == expected
        assert not calls["SQLCompiler.as_sql"]
        return {"ok": True}

    check(api)
