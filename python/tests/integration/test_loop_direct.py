"""Observe real asgiref handoffs around eligible Django calls."""

from __future__ import annotations

import functools
import threading
from functools import partial

import pytest
from asgiref.sync import SyncToAsync, sync_to_async
from django.db import models
from django.db.models.functions import Length, Lower
from django.db.models.signals import post_init
from django.test import override_settings
from django.utils.functional import lazy

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_custom_queryset as custom

on_loop = pg.on_loop
labels = custom.labels
pytestmark = pytest.mark.postgres


@pytest.fixture
def handoffs(monkeypatch):
    calls = []
    handler = SyncToAsync.thread_handler

    def trace(self, *args, **kwargs):
        calls.append(getattr(self.func, "__name__", type(self.func).__name__))
        return handler(self, *args, **kwargs)

    monkeypatch.setattr(SyncToAsync, "thread_handler", trace)
    return calls


def test_bound_reads_do_not_enter_the_asgiref_worker(on_loop, handoffs):
    api = BoltAPI()
    manager = Author.objects.db_manager(pg.ALIAS)
    # Also cover a call wrapped before the ORM is enabled.
    get = sync_to_async(manager.get)

    @api.get("/reads")
    async def read():
        authors = manager.order_by("name")
        handoffs.clear()
        ada = await get(name="Ada")
        assert await sync_to_async(authors.get)(pk=ada.pk) == ada
        assert await sync_to_async(partial(manager.get, name="Ada"))() == ada
        assert await sync_to_async(models.QuerySet.count)(authors) == 3
        assert await sync_to_async(authors.first)() == ada
        assert await sync_to_async(authors.last)() == await sync_to_async(authors.latest)("name")
        assert await sync_to_async(authors.earliest)("name") == ada
        assert await sync_to_async(authors.count)() == 3
        assert await sync_to_async(manager.exists)()
        assert await sync_to_async(authors.aggregate)(total=models.Count("id")) == {"total": 3}
        assert await sync_to_async(authors.in_bulk)([ada.pk]) == {ada.pk: ada}
        assert await sync_to_async(authors.contains)(ada)
        assert await authors.aexplain()
        assert "Plan" in await sync_to_async(authors.explain)(format="json")
        with pytest.raises(Author.DoesNotExist):
            await get(name="missing")
        assert handoffs == []
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/reads")
        assert response.status_code == 200, response.text


def test_builtin_evaluation_fills_the_original_cache(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/evaluate")
    async def evaluate():
        handoffs.clear()
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        for evaluate in (list, tuple, len, bool, iter):
            qs = authors.values_list("name", flat=True)
            result = await sync_to_async(evaluate)(qs)
            expected = ["Ada", "Bob", "Cy"]
            assert qs._result_cache == expected
            if evaluate is iter:
                assert list(result) == expected
            else:
                assert result == evaluate(expected)
        cached = await sync_to_async(list)(authors)
        cached[0].name = "local"
        cached.pop()
        assert len(authors) == 3
        assert (await sync_to_async(tuple)(authors))[0].name == "local"
        assert await sync_to_async(authors.all().__len__)() == 3
        assert not await sync_to_async(authors.none().__bool__)()
        assert await sync_to_async(models.QuerySet.__len__)(authors.all()) == 3
        assert not await sync_to_async(models.QuerySet.__bool__)(authors.none())
        assert next(await sync_to_async(models.QuerySet.__iter__)(authors.all())) == authors[0]
        assert list(await sync_to_async(authors.values_list("name", flat=True).__iter__)()) == ["Ada", "Bob", "Cy"]
        assert handoffs == []
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/evaluate")
        assert response.status_code == 200, response.text


def test_cloned_annotations_keep_django_converters_on_loop(on_loop, handoffs):
    api = BoltAPI()
    converted = []

    def custom(value, expression, connection):
        converted.append(threading.get_ident())
        return value + 10

    @api.get("/annotations")
    async def annotations():
        authors = (
            Author.objects.using(pg.ALIAS)
            .annotate(size=Length("name"), folded=Lower("name"))
            .order_by("name")
            .values_list("size", "folded")
        )
        handoffs.clear()
        # Query clones share the annotation objects. The first evaluation
        # populates Django's cached convert_value on each expression.
        for _ in range(3):
            assert await sync_to_async(list)(authors.all()) == [(3, "ada"), (3, "bob"), (2, "cy")]
        assert not handoffs
        authors.query.annotations["size"].convert_value = custom
        assert await sync_to_async(list)(authors.all()) == [(13, "ada"), (13, "bob"), (12, "cy")]
        assert handoffs == ["list"]
        assert len(converted) == 3 and threading.get_ident() not in converted
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/annotations")
        assert response.status_code == 200, response.text


def test_bound_writes_follow_the_setting(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/writes")
    async def write():
        tags = Tag.objects.db_manager(pg.ALIAS)
        handoffs.clear()
        obj = await sync_to_async(tags.create)(name="new")
        obj.description = "changed"
        await sync_to_async(obj.save)(using=pg.ALIAS)
        assert await sync_to_async(tags.filter(pk=obj.pk).update)(description="updated") == 1
        assert (await sync_to_async(tags.get)(pk=obj.pk)).description == "updated"
        assert (await sync_to_async(obj.delete)(using=pg.ALIAS))[0] == 1
        assert obj.pk is None
        items = await sync_to_async(tags.bulk_create)([Tag(name="red"), Tag(name="blue")])
        assert all(item.pk for item in items)
        for item in items:
            item.description = "primary"
        assert await sync_to_async(tags.bulk_update)(items, ["description"]) == 2
        assert await sync_to_async(tags.get_or_create)(name="red") == (items[0], False)
        red, created = await sync_to_async(tags.update_or_create)(name="red", defaults={"description": "new"})
        assert not created and red.description == "new"
        assert (await sync_to_async(tags.filter(name="blue").delete)())[0] == 1
        assert not handoffs
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), TestClient(api) as client:
            response = client.get("/writes")
            assert response.status_code == 200, response.text
    finally:
        async_orm.configure()


def test_overrides_signals_and_disabled_writes_stay_on_the_worker(on_loop, handoffs):
    api = BoltAPI()
    hooks = []

    class Authors(models.QuerySet):
        def count(self):
            hooks.append(threading.get_ident())
            return super().count() + 1

    def receiver(sender, **kwargs):
        hooks.append(threading.get_ident())

    @api.get("/custom")
    async def custom():
        handoffs.clear()
        assert await sync_to_async(Authors(model=Author, using=pg.ALIAS).count)() == 4
        qs = Author.objects.using(pg.ALIAS)
        post_init.connect(receiver, sender=Author)
        try:
            assert (await sync_to_async(qs.get)(name="Ada")).name == "Ada"
            assert len(await sync_to_async(list)(pg._posts().select_related("author"))) == 3
            assert len(await sync_to_async(list)(pg._posts().prefetch_related("author"))) == 3
        finally:
            post_init.disconnect(receiver, sender=Author)
        assert len(hooks) == 7 and threading.get_ident() not in hooks
        assert await sync_to_async(qs.filter(name="Ada").update)(bio="changed") == 1
        assert len(handoffs) == 5
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/custom")
        assert response.status_code == 200, response.text


def test_generated_manager_helpers_keep_the_direct_path(labels, handoffs):
    api = BoltAPI()
    label, entry = labels

    @api.get("/manager")
    async def manager():
        handoffs.clear()
        labels = label.objects.db_manager(pg.ALIAS)
        entries = entry.objects.db_manager(pg.ALIAS)
        first = await sync_to_async(labels.create)(name="first")
        await sync_to_async(entries.create)(name="attached", label_id=first.pk)
        assert await sync_to_async(labels.count)() == 1
        assert await sync_to_async(labels.visible().get)(name="first") == first
        assert (await sync_to_async(entries.get)(name="attached")).label_id == first.pk
        assert not handoffs
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/manager")
        assert response.status_code == 200, response.text


def test_unrelated_calls_routers_and_lazy_arguments_use_django(on_loop, handoffs):
    api = BoltAPI()
    seen = []

    class Router:
        def db_for_read(self, model, **hints):
            seen.append(threading.get_ident())
            return pg.ALIAS

    def resolve_name():
        seen.append(threading.get_ident())
        return "Ada"

    @api.get("/other")
    async def other():
        handoffs.clear()
        assert await sync_to_async(list)([1, 2]) == [1, 2]
        assert await sync_to_async(Author.objects.count)() == 3
        authors = Author.objects.using(pg.ALIAS)
        name = lazy(resolve_name, str)()
        assert (await sync_to_async(authors.get)(name=name)).name == "Ada"
        assert len(seen) >= 2 and threading.get_ident() not in seen
        with pytest.raises(TypeError, match="count"):
            await sync_to_async(authors.count)(bad=True)
        with pytest.raises(TypeError, match="count"):
            await sync_to_async(partial(authors.count, bad=True))()
        assert await sync_to_async(authors.none().count, thread_sensitive=False)() == 0
        assert len(handoffs) == 6
        if hasattr(functools, "Placeholder"):
            delayed = partial(authors.get, functools.Placeholder, models.Q(email="ada@example.com"))
            assert (await sync_to_async(delayed)(models.Q(name="Ada"))).name == "Ada"
            assert len(handoffs) == 7
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        response = client.get("/other")
        assert response.status_code == 200, response.text


def test_refresh_and_prefetch_keep_django_cache_semantics_without_handoffs(on_loop, handoffs):
    api = BoltAPI()

    @api.get("/refresh")
    async def refresh():
        posts = pg._posts()
        post = await posts.aget(title="Loops")
        handoffs.clear()
        await models.aprefetch_related_objects([post], "author", "tags")
        assert post.author.name == "Ada"
        assert sorted(tag.name for tag in post.tags.all()) == ["django", "rust"]
        post.title = post.content = "local"
        await post.arefresh_from_db(fields=["content"])
        assert post.title == "local" and post.content == "text"
        assert post.author.name == "Ada" and len(post.tags.all()) == 2
        await sync_to_async(post.refresh_from_db)(using=pg.ALIAS)
        assert post.title == "Loops"
        assert "author" not in post._state.fields_cache and not post._prefetched_objects_cache
        await post.arefresh_from_db(from_queryset=posts.select_related("author"))
        assert post.author.name == "Ada"
        deferred = await posts.only("title").aget(pk=post.pk)
        deferred.title = "edited"
        await deferred.arefresh_from_db()
        assert deferred.title == "Loops" and "content" in deferred.get_deferred_fields()
        await deferred.arefresh_from_db(fields=["content"])
        assert deferred.content == "text"
        post.pk = -1
        with pytest.raises(type(post).DoesNotExist):
            await post.arefresh_from_db()
        assert not handoffs
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/refresh")
        assert response.status_code == 200, response.text


def test_refresh_and_prefetch_leave_custom_code_on_the_worker(on_loop, handoffs):
    api = BoltAPI()
    calls = []

    def observe(sender, **kwargs):
        calls.append(threading.get_ident())

    @api.get("/custom-refresh")
    async def refresh():
        post = await pg._posts().aget(title="Loops")
        handoffs.clear()
        post_init.connect(observe, sender=Author)
        try:
            await models.aprefetch_related_objects([post], "author")
            await post.author.arefresh_from_db()
        finally:
            post_init.disconnect(observe, sender=Author)
        assert len(handoffs) == len(calls) == 2 and threading.get_ident() not in calls
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/custom-refresh")
        assert response.status_code == 200, response.text
