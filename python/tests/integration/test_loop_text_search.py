"""Full-text results and bindings on both PostgreSQL cursor modes."""

from __future__ import annotations

import pytest
from django.contrib.postgres.search import SearchHeadline, SearchQuery, SearchRank, SearchVector

from django_bolt import BoltAPI
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_text_search_rank_and_headline_parameters(on_loop):
    def query():
        vector = SearchVector("title", "content", config="english", weight="A")
        term = SearchQuery("loop", config="english")
        return (
            pg._posts()
            .alias(words=vector)
            .filter(words=term)
            .annotate(
                score=SearchRank(vector, term, normalization=2, cover_density=True),
                snippet=SearchHeadline(
                    "title", term, config="english", start_sel="[", stop_sel="]", highlight_all=True
                ),
            )
            .values_list("title", "score", "snippet")
            .order_by("title")
        )

    expected = list(query())
    assert len(expected) == 1 and expected[0][2] == "[Loops]"
    statement = query().query.get_compiler(pg.ALIAS).as_sql()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert compile_statement(query().query.get_compiler(pg.ALIAS)) == statement
        assert [row async for row in query()] == expected
        return {"ok": True}

    check(api)
