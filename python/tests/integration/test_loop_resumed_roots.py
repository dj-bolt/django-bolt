"""A pristine shared Django query can remain private to its original QuerySet."""

from __future__ import annotations

import asyncio

import pytest
from django.db.models import Count, F, Q, QuerySet
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop


@pytest.mark.parametrize("inspect_inside", [False, True])
def test_empty_parent_is_independent_of_children(on_loop, inspect_inside):
    # Build the reference independently, outside the worker's interception.
    before = Author.objects.using(pg.ALIAS)
    expected = before.filter(name="Ada").order_by("name").values("name").query
    sql = expected.get_compiler(using=pg.ALIAS).as_sql()
    posts = BlogPost.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        parent = Author.objects.using(pg.ALIAS) if inspect_inside else before
        source = parent.query
        assert type(source) is Query
        with django_calls() as calls:
            child = parent.filter(name="Ada").order_by("name").values("name")
            sibling = parent.values_list("name", flat=True).order_by("name")
            post = posts.select_related("author").filter(title="Loops")
            ada = await parent.aget(name="Ada")
            assert ada.name == "Ada" and ada._state.db == pg.ALIAS
            assert (await post.aget()).author == ada
            assert not calls, calls
        assert parent.query is source and not source.where.children
        assert not source.alias_map and parent._result_cache is None
        source.add_q(Q(name="Bob"))
        assert [name async for name in sibling] == ["Ada", "Bob", "Cy"]
        assert [row async for row in child] == [{"name": "Ada"}]
        assert child.query.get_compiler(using=pg.ALIAS).as_sql() == sql
        assert child.query.used_aliases == expected.used_aliases
        assert child.query is not source
        with pytest.raises(Author.DoesNotExist):
            await parent.aget(name="Ada")
        assert (await parent.aget()).name == "Bob"
        assert parent.query is source and parent._result_cache is None
        return {"ok": True}

    check(api)


def test_empty_filters_do_not_imply_an_empty_query(on_loop):
    parent = Author.objects.using(pg.ALIAS)
    locked = parent.select_for_update()
    deferred = parent.defer("bio")
    sliced = parent[:1]
    missing = parent.none()
    unordered = BlogPost.objects.using(pg.ALIAS).order_by()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert locked.filter(name="Ada").query.select_for_update is True
        assert (await deferred.aget(name="Ada")).get_deferred_fields() == {"bio"}
        with pytest.raises(TypeError, match="slice"):
            sliced.filter(name="Ada")
        assert not await missing.filter(name="Ada").aexists()
        assert not unordered.filter(published=True).ordered
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("hook", ["instance", "class", "setup"])
def test_live_query_clone_hooks_are_observed_once(on_loop, monkeypatch, hook):
    parent = Author.objects.using(pg.ALIAS)
    root = parent.query
    target = root.where
    original = WhereNode.clone
    calls = []
    api = BoltAPI()

    def restrict(node):
        result = original(node)
        if node is target:
            calls.append(hook)
            result.children.append(NothingNode())
        return result

    def setup(query):
        calls.append(hook)
        query.set_empty()

    @api.get("/read")
    async def read():
        assert (await parent.aget(name="Ada")).name == "Ada"
        with monkeypatch.context() as patch:
            if hook == "instance":
                patch.setattr(target, "clone", lambda: restrict(target))
            elif hook == "class":
                patch.setattr(WhereNode, "clone", restrict)
            else:
                patch.setattr(Query, "_setup_query", setup, raising=False)
            child = parent.filter(name="Ada")
            assert calls == [hook]
        assert not await child.aexists()
        assert parent.query is root and not root.where.children
        assert (await parent.aget(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)


def test_resumed_children_match_django_with_a_preexisting_query(on_loop):
    # Use Django's original compiler before starting the loop. Both operands
    # would otherwise be eligible for native planning.
    parent = Author.objects.using(pg.ALIAS)
    conditions = ({"pk__gte": 0}, {"name__in": ["Cy", "Bob"]}, {"name__startswith": "A"}, {"pk": None})

    def branch(rows, condition):
        return rows.filter(**condition).annotate(copy=F("name")).order_by("pk")

    def compile_sql(rows):
        return rows.query.get_compiler(using=pg.ALIAS).as_sql()

    expected = [branch(parent, condition) for condition in conditions]
    statements = [compile_sql(rows) for rows in expected]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for condition, reference, statement in zip(conditions, expected, statements, strict=True):
            rows = branch(parent, condition)
            assert compile_sql(rows) == statement
            assert rows.query.used_aliases == reference.query.used_aliases
            assert [a.copy async for a in rows] == [a.name async for a in reference]
        return {"ok": True}

    check(api)


def test_shared_query_is_not_bound_to_the_first_caller(on_loop):
    rows = Author.objects.using(pg.ALIAS)
    original = rows.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = ["Ada", "Bob", "Cy"] * 4
        results = await asyncio.gather(*(rows.aget(name=name) for name in names))
        assert [author.name for author in results] == names
        assert len({id(author) for author in results}) == len(names)
        assert rows.query is original
        assert not original.where.children
        assert rows._result_cache is None
        assert await rows.acount() == 3
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_read_methods_use_private_queries_and_keep_a_shared_root_live(on_loop):
    parent = Author.objects.using(pg.ALIAS)
    source = parent.query
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            assert await parent.acount() == 3
            assert await parent.aexists()
            assert (await parent.afirst()).name == "Ada"
            assert (await parent.alast()).name == "Cy"
            assert (await parent.aearliest("name")).name == "Ada"
            assert (await parent.alatest("name")).name == "Cy"
            assert await parent.aaggregate(total=Count("id")) == {"total": 3}
            with pytest.raises(Author.MultipleObjectsReturned, match="returned 3"):
                await parent.aget()
            assert not calls, calls
        assert parent.query is source
        assert not source.alias_map and parent._result_cache is None
        source.add_q(Q(name="Bob"))
        assert await parent.acount() == 1
        assert await parent.aexists()
        assert (await parent.alast()).name == "Bob"
        assert await parent.aaggregate(total=Count("id")) == {"total": 1}
        with pytest.raises(Author.DoesNotExist):
            await parent.aget(name="Cy")
        source.set_empty()
        assert await parent.afirst() is None
        assert await parent.acount() == 0
        assert not await parent.aexists()
        return {"ok": True}

    check(api)


def test_read_methods_check_terminal_hooks_every_time(on_loop, monkeypatch):
    parent = Author.objects.using(pg.ALIAS)
    api = BoltAPI()
    calls = []

    def count_query(query, using, aggregate_exprs):
        calls.append("count")
        return {"__count": 17}

    def clear(query):
        calls.append("exists")
        clear_select(query)
        query.set_empty()

    def refuse(queryset, method):
        calls.append(method)
        raise ValueError("application requires explicit ordering")

    clear_select = Query.clear_select_clause

    @api.get("/read")
    async def read():
        assert await parent.acount() == 3
        assert await parent.aexists()
        assert (await parent.afirst()).name == "Ada"
        with monkeypatch.context() as patch:
            patch.setattr(Count, "template", "(COUNT(*) + 2)", raising=False)
            assert await parent.acount() == 5
        with monkeypatch.context() as patch:
            patch.setattr(Query, "get_aggregation", count_query)
            assert await parent.acount() == 17
            patch.setattr(Query, "clear_select_clause", clear)
            assert not await parent.aexists()
            patch.setattr(QuerySet, "_check_ordering_first_last_queryset_aggregation", refuse)
            with pytest.raises(ValueError, match="explicit ordering"):
                await parent.afirst()
        assert calls == ["count", "exists", "first"]
        assert await parent.acount() == 3
        assert await parent.aexists()
        return {"ok": True}

    check(api)
