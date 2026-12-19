"""Exercise standard reads passed to asgiref through a real PostgreSQL worker."""

from __future__ import annotations

import operator
import sys
import threading
from functools import partial

import pytest
from asgiref.sync import sync_to_async
from django.db import models
from django.db.models.functions import Length
from django.db.models.lookups import Exact
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init
from django.test.utils import register_lookup

from django_bolt import BoltAPI
from django_bolt._orm_schema import Schema
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


def test_direct_reads_validate_the_schema_once_per_execution(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        manager = Author.objects.db_manager(pg.ALIAS)
        authors = manager.order_by("name")
        ada = await authors.aget(name="Ada")
        checks = []

        def trace(frame, event, arg):
            if event == "call" and frame.f_code is Schema.accepts.__code__:
                checks.append(frame.f_locals["lookups"])

        handoffs.clear()
        previous = sys.getprofile()
        sys.setprofile(trace)
        try:
            assert await sync_to_async(manager.get)(pk=ada.pk) == ada
            assert await sync_to_async(authors.count)() == 3
            assert await sync_to_async(authors.exists)()
            assert await sync_to_async(authors.first)() == ada
            assert (await sync_to_async(authors.last)()).name == "Cy"
            assert (await sync_to_async(list)(authors))[0] == ada
        finally:
            sys.setprofile(previous)
        assert not handoffs
        assert len(checks) == 6
        assert checks[0] == ((0, "exact"),)
        return {"ok": True}

    check(api)


def test_direct_subscripts_preserve_clones_limits_and_cache(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        qs = Author.objects.using(pg.ALIAS).order_by("name")
        names = qs.values_list("name", flat=True)
        handoffs.clear()
        with django_calls() as calls:
            assert (await sync_to_async(operator.getitem)(qs, 0)).name == "Ada"
            assert await sync_to_async(names.__getitem__)(1) == "Bob"
            assert await sync_to_async(models.QuerySet.__getitem__)(names, 2) == "Cy"
            with pytest.raises(IndexError):
                await sync_to_async(operator.getitem)(qs, 10)
            assert await sync_to_async(operator.getitem)(names, slice(0, 3, 2)) == ["Ada", "Cy"]
            assert await sync_to_async(operator.getitem)(names, slice(1, None, -1)) == ["Cy", "Bob"]
            child = await sync_to_async(names.__getitem__)(slice(1, 3))
            assert child._result_cache is None
            zero = await sync_to_async(names.__getitem__)(slice(None, None, 0))
            assert zero._result_cache is None
            assert await sync_to_async(child.__getitem__)(0) == "Bob"
            assert qs._result_cache is names._result_cache is child._result_cache is None
            rows = await sync_to_async(list)(qs)
            assert await sync_to_async(qs.__getitem__)(0) is rows[0]
            assert await sync_to_async(operator.getitem)(qs, slice(0, 3, 2)) == rows[::2]
            with pytest.raises(ValueError, match="slice step"):
                await sync_to_async(operator.getitem)(qs, slice(None, None, 0))
        assert not handoffs
        assert not calls
        return {"ok": True}

    check(api)


def test_direct_subscripts_keep_hooks_and_invalid_inputs_on_django(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    class Authors(models.QuerySet):
        def __getitem__(self, key):
            hooks.append(threading.get_ident())
            return "override"

    class Index(int):
        def __lt__(self, value):
            hooks.append(threading.get_ident())
            return super().__lt__(value)

    def receiver(sender, **kwargs):
        hooks.append(threading.get_ident())

    @api.get("/read")
    async def read():
        qs = Author.objects.using(pg.ALIAS).order_by("name")
        getitem = sync_to_async(operator.getitem)
        handoffs.clear()
        assert await getitem(Authors(model=Author, using=pg.ALIAS), 1) == "override"
        assert (await getitem(qs, Index(1))).name == "Bob"
        post_init.connect(receiver, sender=Author)
        try:
            assert (await getitem(qs, 0)).name == "Ada"
        finally:
            post_init.disconnect(receiver, sender=Author)
        assert len(hooks) >= 3 and threading.get_ident() not in hooks
        assert len(handoffs) == 3
        with pytest.raises(ValueError, match="Negative indexing"):
            await getitem(qs, -1)
        with pytest.raises(TypeError, match="indices must be integers or slices"):
            await getitem(qs, "name")
        assert qs._result_cache is None
        return {"ok": True}

    check(api)


def test_direct_reads_accept_private_helpers_but_recheck_live_overrides(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    hooks = []

    class Authors(models.QuerySet):
        def _named(self, name):
            return self.filter(name=name)

    class Manager(models.Manager.from_queryset(Authors)):
        def _active(self):
            return self.get_queryset()

    def get_queryset(manager):
        hooks.append(threading.get_ident())
        return models.Manager.get_queryset(manager).exclude(name="Cy")

    def extra(obj):
        raise AssertionError("Resolved a private descriptor")

    manager = Manager()
    manager.model = Author
    manager = manager.db_manager(pg.ALIAS)

    @api.get("/read")
    async def read():
        handoffs.clear()
        with django_calls() as calls:
            assert (await sync_to_async(manager.get)(name="Ada")).name == "Ada"
            assert await sync_to_async(manager._active()._named("Bob").exists)()
        assert not handoffs
        assert not calls
        with monkeypatch.context() as patch:
            patch.setattr(Manager, "get_queryset", get_queryset)
            assert await sync_to_async(manager.count)() == 2
        with monkeypatch.context() as patch:
            patch.setattr(Manager, "_active", property(extra))
            assert await sync_to_async(manager.count)() == 3
        assert len(hooks) == 1 and threading.get_ident() not in hooks
        assert len(handoffs) == 2
        return {"ok": True}

    check(api)


def test_magic_lookup_on_queryset_keeps_the_original_worker(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    class Authors(models.QuerySet):
        def __getattr__(self, name):
            hooks.append(threading.get_ident())
            raise AttributeError(name)

    @api.get("/read")
    async def read():
        qs = Authors(model=Author, using=pg.ALIAS)
        hooks.clear()
        handoffs.clear()
        assert (await sync_to_async(qs.get)(name="Ada")).name == "Ada"
        assert handoffs == ["get"]
        assert threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_get_preserves_call_errors_and_late_lookup_registration(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    class CustomExact(Exact):
        lookup_name = "exact"

        def get_prep_lookup(self):
            hooks.append(threading.get_ident())
            self.rhs = "Bob"
            return super().get_prep_lookup()

    @api.get("/read")
    async def read():
        qs = Author.objects.using(pg.ALIAS)
        get = sync_to_async(qs.get)
        assert (await get(name="Ada")).name == "Ada"
        handoffs.clear()
        with register_lookup(Author._meta.get_field("name"), CustomExact):
            assert (await get(name="Ada")).name == "Bob"
        assert len(hooks) == 1 and threading.get_ident() not in hooks
        assert handoffs == ["get"]
        with pytest.raises(TypeError, match="self"):
            await sync_to_async(partial(qs.get, self=qs))(name="Ada")
        with pytest.raises(TypeError, match="first"):
            await sync_to_async(qs.first)(1)
        assert (await get(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("owner", ["manager", "queryset"])
def test_custom_instance_dict_is_not_iterated_during_direct_dispatch(on_loop, handoffs, owner):
    api = BoltAPI()
    hooks = []

    class State(dict):
        def __iter__(self):
            hooks.append(threading.get_ident())
            return super().__iter__()

    @api.get("/read")
    async def read():
        manager = Author.objects.db_manager(pg.ALIAS)
        source = manager if owner == "manager" else manager.all()
        source.__dict__ = State(vars(source))
        handoffs.clear()
        assert (await sync_to_async(source.get)(name="Bob")).name == "Bob"
        assert threading.get_ident() not in hooks
        assert handoffs == ["get"]
        return {"ok": True}

    check(api)


def test_direct_get_keeps_custom_related_instance_dicts_on_django(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        ada = await authors.aget(name="Ada")
        bob = await authors.aget(name="Bob")

        class State(dict):
            def get(self, key, default=None):
                hooks.append(threading.get_ident())
                return ada.pk if key == "id" else super().get(key, default)

        bob.__dict__ = State(vars(bob))
        get = sync_to_async(pg._posts().filter(published=True).get)
        handoffs.clear()
        assert (await get(author=bob)).title == "Pools"
        assert (await get(author__in=[bob])).title == "Pools"
        assert threading.get_ident() not in hooks
        assert handoffs == ["get", "get"]
        return {"ok": True}

    check(api)


def test_direct_subscripts_also_use_resolved_django_queries(on_loop, handoffs):
    api = BoltAPI()
    # This query and bound method both predate the event loop.
    authors = Author.objects.using(pg.ALIAS).order_by("name")
    get = sync_to_async(authors.__getitem__)

    @api.get("/read")
    async def read():
        sizes = authors.annotate(size=Length("name")).values_list("size", flat=True)
        handoffs.clear()
        assert (await get(1)).name == "Bob"
        assert await sync_to_async(operator.getitem)(sizes, slice(1, 3, 1)) == [3, 2]
        assert authors._result_cache is sizes._result_cache is None
        assert not handoffs
        return {"ok": True}

    check(api)


def test_direct_evaluation_keeps_annotation_setters_on_the_worker(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    hooks = []

    def assign(author, value):
        hooks.append(threading.get_ident())
        author.assigned = value

    monkeypatch.setattr(Author, "label", property(fset=assign), raising=False)

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        for qs in (
            authors.annotate(label=models.F("name")),
            authors.annotate(label=Length("name")),
            authors.extra(select={"label": "42"}),
        ):
            handoffs.clear()
            row = await sync_to_async(operator.getitem)(qs, 0)
            await sync_to_async(qs._fetch_all)()
            assert row.assigned == qs[0].assigned
            assert handoffs == ["getitem", "_fetch_all"]
        assert len(hooks) == 12 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_get_checks_the_iterator_of_a_resolved_query(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    authors = Author.objects.using(pg.ALIAS)
    hooks = []
    original = ModelIterable.__iter__

    def iterate(iterable):
        hooks.append(threading.get_ident())
        return original(iterable)

    @api.get("/read")
    async def read():
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(ModelIterable, "__iter__", iterate)
            assert (await sync_to_async(authors.get)(name="Bob")).name == "Bob"
        assert handoffs == ["get"]
        assert len(hooks) == 1 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_first_and_last_respect_a_live_ordering_hook(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    hooks = []

    def unordered(qs):
        hooks.append(threading.get_ident())
        return False

    @api.get("/read")
    async def read():
        qs = Author.objects.using(pg.ALIAS).order_by("-name")
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(models.QuerySet, "ordered", property(unordered))
            assert (await sync_to_async(qs.first)()).name == "Ada"
            assert (await sync_to_async(qs.last)()).name == "Cy"
        assert handoffs == ["first", "last"]
        assert len(hooks) == 2 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_first_and_last_preserve_resolved_query_slices(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    authors = Author.objects.using(pg.ALIAS).order_by("name")
    hooks = []
    original = models.QuerySet.__getitem__

    def second(qs, key):
        hooks.append(threading.get_ident())
        return original(qs, slice(1, 2))

    @api.get("/read")
    async def read():
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(models.QuerySet, "__getitem__", second)
            assert (await sync_to_async(authors.first)()).name == "Bob"
            assert (await sync_to_async(authors.last)()).name == "Bob"
        assert handoffs == ["first", "last"]
        assert len(hooks) == 2 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_get_defers_to_a_replaced_evaluation_hook(on_loop, handoffs, monkeypatch):
    api = BoltAPI()
    hooks = []
    original = models.QuerySet.__len__

    def length(qs):
        if qs.model is Author:
            hooks.append(threading.get_ident())
        return original(qs)

    @api.get("/read")
    async def read():
        qs = Author.objects.using(pg.ALIAS)
        get = sync_to_async(qs.get)
        assert (await get(name="Ada")).name == "Ada"
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setattr(models.QuerySet, "__len__", length)
            assert (await get(name="Bob")).name == "Bob"
        assert handoffs == ["get"]
        assert len(hooks) == 1 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_direct_fetch_all_fills_the_cache_and_keeps_django_fallback(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    def receiver(sender, **kwargs):
        hooks.append(threading.get_ident())

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        handoffs.clear()
        assert await sync_to_async(authors._fetch_all)() is None
        rows = authors._result_cache
        assert [author.name for author in rows] == ["Ada", "Bob", "Cy"]
        assert await sync_to_async(models.QuerySet._fetch_all)(authors) is None
        assert authors._result_cache is rows
        assert not handoffs
        post_init.connect(receiver, sender=Author)
        try:
            fresh = authors.all()
            assert await sync_to_async(fresh._fetch_all)() is None
            assert fresh._result_cache == rows
        finally:
            post_init.disconnect(receiver, sender=Author)
        assert handoffs == ["_fetch_all"]
        assert len(hooks) == 3 and threading.get_ident() not in hooks
        return {"ok": True}

    check(api)


def test_cached_count_and_exists_do_not_need_a_compilable_query(on_loop, handoffs, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        one, empty = authors.filter(name="Ada"), authors.filter(name="missing")
        assert [row.name async for row in one] == ["Ada"]
        assert [row async for row in empty] == []
        handoffs.clear()
        with monkeypatch.context() as patch:
            patch.setitem(vars(Author._meta.get_field("name")), "get_col", object())
            for cached, count in ((one, 1), (empty, 0)):
                assert await sync_to_async(cached.count)() == count
                assert await sync_to_async(cached.exists)() is bool(count)
        assert not handoffs
        return {"ok": True}

    check(api)
