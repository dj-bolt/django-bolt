"""Compilation reuse for Django's aggregate SELECTs on PostgreSQL."""

from __future__ import annotations

import pytest
from django.db.models import Avg, Count, FloatField, IntegerField, Max, Min, Q, Sum
from django.db.models.expressions import RawSQL
from django.db.models.sql.compiler import SQLCompiler

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg

loop_selects = pg.loop_selects
on_loop = pg.on_loop

pytestmark = pytest.mark.postgres


@pytest.fixture
def compiles(monkeypatch):
    models = []
    original = SQLCompiler.get_select

    def track(compiler, *args, **kwargs):
        if compiler.query.model in (Author, BlogPost):
            models.append(compiler.query.model)
        return original(compiler, *args, **kwargs)

    monkeypatch.setattr(SQLCompiler, "get_select", track)
    return models


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_aggregate_sql_reuse_preserves_bindings_and_converters(on_loop, loop_selects, compiles):
    api = BoltAPI()

    @api.get("/aggregates")
    async def aggregates():
        for prefix, total, first, last in (
            ("L", 2, "Lanes", "Loops"),
            ("P", 1, "Pools", "Pools"),
            ("%", 0, None, None),
            ("L", 2, "Lanes", "Loops"),
        ):
            result = (
                await pg._posts()
                .filter(title__startswith=prefix)
                .aaggregate(Count("id"), first=Min("title"), last=Max("title"))
            )
            assert result == {"id__count": total, "first": first, "last": last}
        assert len(compiles) == 1
        assert len(loop_selects) == 4
        for _ in range(2):
            totals = await pg._posts().aaggregate(total=Count("published"), mean=Avg("id"))
            assert totals["total"] == 3 and isinstance(totals["mean"], float)
            assert await pg._posts().aaggregate(total=Count("published", distinct=True)) == {"total": 2}
            assert await pg._posts().aaggregate(total=Count("*")) == {"total": 3}
        assert len(compiles) == 4
        assert len(loop_selects) == 10

        # Explicit conversion goes through the full Django compiler.
        as_float = await pg._posts().aaggregate(total=Sum("id", output_field=FloatField()))
        as_int = await pg._posts().aaggregate(total=Sum("id", output_field=IntegerField()))
        assert as_float == as_int
        assert type(as_float["total"]) is float and type(as_int["total"]) is int
        assert len(compiles) == 6
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/aggregates").json() == {"ok": True}


def test_annotation_sql_reuse_preserves_groups_aliases_and_column_order(on_loop, loop_selects, compiles):
    api = BoltAPI()

    @api.get("/annotations")
    async def annotations():
        for prefix, expected in (("L", [(False, 1), (True, 1)]), ("P", [(True, 1)])):
            qs = pg._posts().filter(title__startswith=prefix).order_by("published")
            groups = qs.values("published").annotate(n=Count("id"))
            assert [(r["published"], r["n"]) async for r in groups] == expected
            assert [r async for r in groups.values_list("n", "published")] == [(n, value) for value, n in expected]
            # A model annotation needs Django's LEFT JOIN and a different GROUP BY.
            authors = Author.objects.using(pg.ALIAS).annotate(n=Count("posts")).order_by("name")
            assert [(a.name, a.n) async for a in authors] == [("Ada", 2), ("Bob", 1), ("Cy", 0)]
        assert len(compiles) == 3
        assert len(loop_selects) == 6
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/annotations").json() == {"ok": True}


def test_aggregate_cache_keeps_nonstandard_expressions_on_django_compiler(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/other")
    async def other():
        for value in (1, 7):
            assert await pg._posts().aaggregate(n=Sum(RawSQL("%s::int", [value]))) == {"n": value * 3}
            assert await pg._posts().filter(title="missing").aaggregate(n=Sum("id", default=value)) == {"n": value}
        for prefix, total in (("L", 2), ("P", 1)):
            assert await pg._posts().aaggregate(n=Count("pk", filter=Q(title__startswith=prefix))) == {"n": total}
        assert len(loop_selects) == 6
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/other").json() == {"ok": True}
