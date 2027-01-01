"""Bounded compilation across changes to the WHERE clause."""

from __future__ import annotations

import pytest
from django.db.models import Q
from django.db.models.expressions import RawSQL

from django_bolt import BoltAPI, _orm_compiler
from django_bolt.testing import TestClient
from tests.test_models import BlogPost

from . import test_async_orm_on_loop_postgres as pg

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_one_select_per_operation_across_in_list_widths(on_loop, loop_selects, monkeypatch):
    api = BoltAPI()
    compiles = []
    original = _orm_compiler.SQLCompiler.get_select

    def record(compiler, *args, **kwargs):
        if compiler.query.model is BlogPost:
            compiles.append(compiler.query.model)
        return original(compiler, *args, **kwargs)

    monkeypatch.setattr(_orm_compiler.SQLCompiler, "get_select", record)
    monkeypatch.setattr(_orm_compiler, "_LIMIT", 3)

    @api.get("/churn")
    async def churn():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
        for n in (1, 2, 5, 20, 50, 1, 2, 193, 2):
            target = ("Ada", "Bob", "nobody' OR TRUE --")[n % 3]
            expected = {"Ada": ["Lanes", "Loops"], "Bob": ["Pools"]}.get(target, [])
            authors = [target, None, target, *(str(i) for i in range(n))]
            qs = posts.filter(author__name__in=authors)
            assert await qs.acount() == len(expected)
            assert await qs.aexists() == bool(expected)
            assert [p.title async for p in qs.select_related("author")[:2] if p.author.name == target] == expected
        assert len(compiles) == 3
        assert len(loop_selects) == 27

        # Empty IN is resolved by Django before reaching the database.
        for names in ([], [None]):
            qs = posts.filter(author__name__in=names)
            assert await qs.acount() == 0
            assert not await qs.aexists()
            assert [p async for p in qs.select_related("author")[:2]] == []
        assert len(loop_selects) == 27
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/churn").json() == {"ok": True}


def test_recompile_complete_predicate_without_retaining_it(on_loop):
    cache = _orm_compiler.SelectCache()
    posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
    miss = "not a parameter to retain' OR TRUE --"
    for predicate in (
        Q(title__in=[miss], pk__in=[4, 5]),
        Q(pk__in=[1, 2, 3]) | Q(title__in=["Loops", "Pools"]),
        ~Q(title__in=["Lanes"]) & ~Q(pk__in=[3]),
        Q(title__in=["Pools", None, "Loops"]) & Q(pk__in=[2]),
    ):
        query = posts.filter(predicate).values("title", "pk")[1:5].query
        compiler = query.get_compiler(pg.ALIAS)
        assert cache.compile(compiler) == query.clone().get_compiler(pg.ALIAS).as_sql()
        assert miss not in repr(cache.entries)
    assert len(cache.entries) == 1

    # SQL expressions, custom parameters, and subqueries stay with Django.
    for value in (RawSQL("SELECT %s", [miss]), posts.filter(title=miss).values("title")):
        query = posts.filter(title__in=value).query
        assert cache.compile(query.get_compiler(pg.ALIAS)) == query.clone().get_compiler(pg.ALIAS).as_sql()
    assert len(cache.entries) == 1


def test_do_not_split_ambiguous_or_oversized_sql():
    predicate = "id IN (%s)"
    assert _orm_compiler._parts("SELECT id FROM tab WHERE id IN (%s) LIMIT 1", predicate) == (
        "SELECT id FROM tab WHERE ",
        " LIMIT 1",
    )
    assert _orm_compiler._parts('SELECT "tag WHERE id IN (%s)" FROM tab WHERE id IN (%s)', predicate) is None
    assert _orm_compiler._parts("SELECT id FROM tab", predicate) is None
    assert _orm_compiler._parts("SELECT id FROM tab WHERE id IN (%s)" + " " * 4096, predicate) is None
