"""Django keeps the same operands and scope when filtering a concrete QuerySet."""

from __future__ import annotations

import pytest
from django.db.models import Q
from django.db.models.sql.query import Query

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop


def test_appended_predicate_preserves_the_parent_and_shared_operands(on_loop):
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-title")
    ada = Author.objects.using(pg.ALIAS).get(name="Ada")
    query = posts.query
    predicate = query.where.children[0]
    expected = posts.filter(author_id=ada.pk).query.get_compiler(using=pg.ALIAS).as_sql()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        branch = posts.filter(author_id=ada.pk)
        assert branch.query.get_compiler(using=pg.ALIAS).as_sql() == expected
        assert (await branch.afirst()).title == "Loops"
        assert (await posts.afirst()).title == "Pools"
        predicate.rhs = 1000
        assert await branch.afirst() is None
        predicate.rhs = 0
        assert (await branch.alast()).title == "Lanes"
        branch.query.add_q(Q(title="Missing"))
        assert not await branch.aexists()
        assert await posts.acount() == 3
        assert posts.query is query and posts._result_cache is None
        return {"ok": True}

    check(api)


def test_appended_predicate_runs_replaced_scope_filter(on_loop, monkeypatch):
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0)
    ada = Author.objects.using(pg.ALIAS).get(name="Ada")
    original = Query.add_q
    events = []
    api = BoltAPI()

    def scoped(self, condition, *args, **kwargs):
        events.append(self.model)
        return original(self, condition & Q(title="Lanes"), *args, **kwargs)

    @api.get("/read")
    async def read():
        assert await posts.filter(author_id=ada.pk).acount() == 2
        with monkeypatch.context() as patch:
            patch.setattr(Query, "add_q", scoped)
            selected = posts.filter(author_id=ada.pk)
            excluded = posts.filter(title="Loops")
        assert events == [BlogPost, BlogPost]
        assert (await selected.aget()).title == "Lanes"
        assert not await excluded.aexists()
        assert await posts.filter(author_id=ada.pk).acount() == 2
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("name", ["add_q", "_add_q", "build_filter", "build_lookup", "resolve_lookup_value"])
def test_a_late_filter_hook_only_changes_new_predicates(on_loop, monkeypatch, name):
    original = getattr(Query, name)
    api = BoltAPI()

    def replace(query, condition, *args, **kwargs):
        if name == "build_filter":
            condition = ("name", "Bob")
        elif name == "build_lookup":
            args = (args[0], "Bob")
        elif name == "resolve_lookup_value":
            condition = "Bob"
        else:
            condition = Q(name="Bob")
        return original(query, condition, *args, **kwargs)

    @api.get("/read")
    async def read():
        people = Author.objects.using(pg.ALIAS)
        prior = people.filter(Q(name="Ada")).order_by("name")
        parent = people.filter(Q(name="Ada"))
        with monkeypatch.context() as patch:
            patch.setattr(Query, name, replace)
            assert (await prior.afirst()).name == "Ada"
            assert not await parent.filter(name="Ada").aexists()
            assert (await people.filter(name="Ada").afirst()).name == "Bob"
        assert (await parent.aget()).name == "Ada"
        assert (await people.filter(name="Ada").afirst()).name == "Ada"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["__init__", "add_ordering", "set_limits", "set_values"])
def test_late_construction_hooks_only_change_new_queries(on_loop, monkeypatch, method):
    api = BoltAPI()
    original = getattr(Query, method)

    def override(query, *args, **kwargs):
        if method == "__init__":
            original(query, *args, **kwargs)
            if query.model is Author:
                query.add_q(Q(name="Bob"))
            return
        if query.model is Author:
            if method == "add_ordering":
                args = ("-name",)
            elif method == "set_values":
                args = (("email",),)
            elif method == "set_limits":
                args, kwargs = (), {"low": 1, "high": 2}
        return original(query, *args, **kwargs)

    def people():
        return Author.objects.using(pg.ALIAS).order_by("name").values_list("name", flat=True)[:1]

    @api.get("/read")
    async def read():
        previous = people()
        with monkeypatch.context() as patch:
            patch.setattr(Query, method, override)
            assert [name async for name in previous] == ["Ada"]
            expected = {"__init__": "Bob", "add_ordering": "Cy", "set_values": "ada@example.com", "set_limits": "Bob"}
            assert [name async for name in people()] == [expected[method]]
        assert [name async for name in people()] == ["Ada"]
        return {"ok": True}

    check(api)
