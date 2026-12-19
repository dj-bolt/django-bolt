"""Single-row reads of a filtered QuerySet must use its current predicates."""

from __future__ import annotations

import asyncio

import pytest
from django.db.backends.postgresql import compiler as pg_compiler
from django.db.models import Q
from django.db.models.expressions import OrderBy
from django.db.models.lookups import Exact
from django.db.models.sql.query import Query

from django_bolt import BoltAPI, _orm_terminal
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_private_read_sees_changes_to_a_shared_predicate(on_loop, loop_selects):
    shared = Author.objects.using(pg.ALIAS).filter(name="Ada")
    ordered = shared.order_by("pk")
    parent = shared.query
    condition = parent.where.children[0]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await shared.aget()).name == "Ada"
        assert (await ordered.afirst()).name == "Ada"
        condition.rhs = "Bob"
        assert (await shared.aget()).name == "Bob"
        assert (await ordered.alast()).name == "Bob"
        with pytest.raises(Author.DoesNotExist):
            await shared.aget(name="Ada")
        parent.add_q(Q(name="Ada"))
        assert await shared.afirst() is None
        assert (await ordered.afirst()).name == "Bob"
        assert shared.query is parent
        assert shared._result_cache is ordered._result_cache is None
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 7
        return {"ok": True}

    check(api)


def test_filtered_terminal_order_limits_and_cardinality(on_loop):
    people = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-name")
    groups = Tag.objects.using(pg.ALIAS).filter(pk__gte=0)
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-title")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        first, last = await asyncio.gather(people.afirst(), people.alast())
        assert (first.name, last.name) == ("Cy", "Ada")
        assert (await people[1:].afirst()).name == "Bob"
        assert (await people[1:2].aget()).name == "Bob"
        assert await people[3:].afirst() is None
        with pytest.raises(Author.MultipleObjectsReturned, match="returned 3"):
            await people.aget()
        with pytest.raises(Tag.MultipleObjectsReturned, match="more than 20"):
            await groups.aget()
        ada = posts.filter(author_id=last.pk)
        assert (await ada.afirst()).title == "Loops"
        assert (await ada.alast()).title == "Lanes"
        assert [p.title async for p in ada] == ["Loops", "Lanes"]
        assert (await people.aget(pk=last.pk)).name == "Ada"
        assert people._result_cache is posts._result_cache is None
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("ordering", [True, False])
def test_late_sql_hook_on_filtered_parent_runs_once(on_loop, monkeypatch, ordering):
    shared = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
    by_name = shared.filter(name="Ada")
    calls = []
    api = BoltAPI()

    def reverse_order(self, compiler, connection, **kwargs):
        calls.append("order")
        return '"name" DESC', ()

    def rewrite(self, compiler, connection, **kwargs):
        calls.append("lookup")
        return '"name" = %s', ("Bob",)

    @api.get("/read")
    async def read():
        assert (await shared.afirst()).name == "Ada"
        assert (await by_name.aget()).name == "Ada"
        with monkeypatch.context() as patch:
            if ordering:
                patch.setattr(OrderBy, "as_postgresql", reverse_order, raising=False)
                assert (await shared.afirst()).name == "Cy"
                assert calls == ["order"]
            else:
                patch.setattr(Exact, "as_postgresql", rewrite, raising=False)
                assert (await by_name.aget()).name == "Bob"
                assert calls == ["lookup"]
        assert (await shared.afirst()).name == "Ada"
        assert (await by_name.aget()).name == "Ada"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("replacement", ["factory", "class"])
def test_private_read_uses_live_compiler_after_warmup(on_loop, monkeypatch, replacement):
    parent = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
    shared = Author.objects.using(pg.ALIAS)
    original = Query.get_compiler
    api = BoltAPI()

    def filtered(query, *args, **kwargs):
        query.add_q(Q(name="Bob"))
        return original(query, *args, **kwargs)

    class FilteredCompiler(pg_compiler.SQLCompiler):
        def as_sql(self, *args, **kwargs):
            self.query.add_q(Q(name="Bob"))
            return super().as_sql(*args, **kwargs)

    @api.get("/read")
    async def read():
        assert (await parent.afirst()).name == "Ada"
        with monkeypatch.context() as patch:
            if replacement == "factory":
                patch.setattr(Query, "get_compiler", filtered)
            else:
                patch.setattr(pg_compiler, "SQLCompiler", FilteredCompiler)
            assert (await parent.afirst()).name == "Bob"
            assert (await shared.afirst()).name == "Bob"
            assert (await Author.objects.using(pg.ALIAS).afirst()).name == "Bob"
        assert (await parent.afirst()).name == "Ada"
        return {"ok": True}

    check(api)


def test_private_clone_sql_and_parameter_types_match_django(on_loop):
    people = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)

    def selects():
        for order in [("pk",), ("-name", "id"), ()]:
            for predicate in ({"name": "A%_da"}, {"pk__lte": 99}, {"name__gt": "A"}, {"pk__gte": 0}):
                yield people.filter(**predicate).order_by(*order)[1:4]
        yield people.filter(pk=1).filter(pk=2).filter(pk=1)[:21]
        yield posts.filter(pk__lt=12).filter(author_id=1).order_by("-id")[:1]
        yield posts.filter(pk__gt=2).order_by("title").reverse()[5:7]
        yield posts.filter(title="Loops")[:1]

    expected = []
    for rows in selects():
        compiler = rows.query.get_compiler(using=pg.ALIAS)
        expected.append(compiler.as_sql())
    prepared = list(selects())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (sql, params) in zip(prepared, expected, strict=True):
            compiler = rows.query.get_compiler(using=pg.ALIAS)
            snapshot = vars(compiler).copy()
            compiled = _orm_terminal.compile_private(rows, compiler.connection)
            assert compiled is not None
            statement, values, names = compiled
            assert (statement, values) == (sql, params)
            assert tuple(map(type, values)) == tuple(map(type, params))
            assert names == tuple(field.attname for field in rows.model._meta.concrete_fields)
            assert vars(compiler) == snapshot
            assert rows._result_cache is None
        return {"ok": True}

    check(api)


def test_long_private_reads_preserve_every_filter_after_the_plan_limit(on_loop):
    shared = Author.objects.using(pg.ALIAS)
    for i in range(67):
        shared = shared.filter(pk__gt=-i)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await shared.afirst()).name == "Ada"
        for size in range(60, 68):
            branch = shared.all()
            branch.query.where.children = branch.query.where.children[:size]
            assert (await branch.order_by("name").alast()).name == "Cy"
            assert (await branch.aget(name="Bob")).name == "Bob"
            assert await branch.filter(name="Missing").afirst() is None
        return {"ok": True}

    check(api)
