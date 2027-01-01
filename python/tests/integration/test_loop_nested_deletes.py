"""Keep collected children on Django's deletion plan and the current PostgreSQL lease."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import NotSupportedError, connections, transaction
from django.db.models.deletion import Collector
from django.db.models.signals import m2m_changed, post_delete, post_init

from django_bolt import BoltAPI, _orm_transaction, async_orm
from tests.test_models import Author, BlogPost, Comment

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from . import test_loop_writes
from .test_loop_native import check

on_loop = pg.on_loop
writes = test_loop_writes.writes
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.fixture
def nested(writes):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    authors = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)
    comments = Comment.objects.using(pg.ALIAS)
    ada = authors.get(name="Ada")
    bob = authors.get(name="Bob")
    # One comment is reached through two paths. A second one is collected
    # only through the post, a third one only through the author.
    for author, title in ((ada, "Loops"), (bob, "Lanes"), (ada, "Pools"), (bob, "Pools")):
        comments.create(author=author, post=posts.get(title=title), text=title)
    return authors, posts, comments


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("instance", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_collected_children_match_django_with_and_without_rows(nested, handoffs, instance, empty):
    authors, posts, comments = nested
    author = authors.create(name="unrelated") if empty else authors.get(name="Ada")
    selected = authors.filter(pk=author.pk)
    with transaction.atomic(using=pg.ALIAS):
        expected = selected.delete()
        survivors = list(comments.order_by("pk"))
        transaction.set_rollback(True, using=pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        target = author if instance else selected
        handoffs.clear()
        with pytest.raises(RuntimeError, match="rollback"):
            async with async_orm.atomic(pg.ALIAS):
                assert await target.adelete() == expected
                assert not await selected.aexists()
                assert [row async for row in comments.order_by("pk")] == survivors
                if instance:
                    assert author.pk is None
                raise RuntimeError("rollback")
        assert await selected.aexists()
        assert await comments.acount() == 4
        assert await posts.acount() == 3
        assert await selected.adelete() == expected
        assert await selected.adelete() == (0, {})
        assert [row async for row in comments.order_by("pk")] == survivors
        assert not handoffs, handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("hook", ["collector", "listener", "late_listener"])
def test_nested_delete_respects_child_hooks(nested, handoffs, monkeypatch, hook):
    authors, posts, _ = nested
    target = authors.filter(name="Ada")
    calls = []
    api = BoltAPI()

    def receive(**kwargs):
        calls.append(get_ident())

    if hook == "collector":
        original = Collector.related_objects

        def observe(self, model, fields, objs):
            if model is BlogPost:
                calls.append(get_ident())
            return original(self, model, fields, objs)

        monkeypatch.setattr(Collector, "related_objects", observe)
    elif hook == "listener":
        post_delete.connect(receive, sender=BlogPost)
    else:
        read_all = _orm_transaction.Transaction.all

        async def install(self, query):
            rows = await read_all(self, query)
            if query.model is BlogPost:
                post_delete.connect(receive, sender=BlogPost)
            return rows

        monkeypatch.setattr(_orm_transaction.Transaction, "all", install)

    @api.get("/read")
    async def read():
        handoffs.clear()
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError, match="fall back"):
                await target.adelete()
            assert await target.aexists()
            assert await posts.acount() == 3
        assert not handoffs and not calls
        assert (await target.adelete())[1][BlogPost._meta.label] == 2
        assert handoffs == ["delete"]
        assert len(calls) == (1 if hook == "collector" else 2)
        assert get_ident() not in calls
        return {"ok": True}

    try:
        check(api)
    finally:
        post_delete.disconnect(receive, sender=BlogPost)


@pytest.mark.parametrize("model", [Author, BlogPost])
def test_cascade_checks_late_init_before_building_rows(nested, handoffs, monkeypatch, model):
    authors, posts, _ = nested
    target = authors.filter(name="Ada")
    expected = list((target if model is Author else posts.filter(author__name="Ada")).values_list("pk", flat=True))
    api = BoltAPI()
    calls = []
    execute = async_orm._Pool._execute_on

    def record(instance, **kwargs):
        calls.append((instance.pk, get_ident()))

    async def connect(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith("SELECT ") and model._meta.db_table in sql:
            post_init.connect(record, sender=model)
        return result

    @api.get("/read")
    async def read():
        handoffs.clear()
        monkeypatch.setattr(async_orm._Pool, "_execute_on", connect)
        async with async_orm.atomic(pg.ALIAS):
            try:
                with pytest.raises(NotSupportedError, match="fall back"):
                    await target.adelete()
                assert not handoffs and not calls
                assert await target.aexists()
            finally:
                post_init.disconnect(record, sender=model)
        try:
            assert (await target.adelete())[1][BlogPost._meta.label] == 2
        finally:
            post_init.disconnect(record, sender=model)
        assert handoffs == ["delete"]
        assert sorted(key for key, _ in calls) == sorted(expected)
        assert all(thread != get_ident() for _, thread in calls)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("operation", ["delete", "clear", "remove", "set"])
def test_late_post_delete_receivers_roll_back_without_replay(nested, handoffs, monkeypatch, operation):
    authors, posts, comments = nested
    owner = authors.filter(name="Ada")
    tags = posts.get(title="Loops").tags
    tag = tags.order_by("pk").first()
    target = owner if operation == "delete" else tags
    args = {"delete": (), "clear": (), "remove": (tag,), "set": ([tag],)}[operation]
    signal, sender = (post_delete, Author) if operation == "delete" else (m2m_changed, tags.through)
    events = []
    sent = []
    api = BoltAPI()
    execute = async_orm._Pool._execute_on

    def record(action="post_delete", **kwargs):
        events.append(action)

    def django_execute(run, sql, params, many, context):
        result = run(sql, params, many, context)
        if sql.startswith("DELETE "):
            signal.connect(record, sender=sender)
        return result

    # Django checks for a post receiver after deleting even when there
    # wasn't a listener at the start of the transaction.
    try:
        with transaction.atomic(using=pg.ALIAS):
            with connections[pg.ALIAS].execute_wrapper(django_execute):
                getattr(target, operation)(*args)
            transaction.set_rollback(True, using=pg.ALIAS)
    finally:
        signal.disconnect(record, sender=sender)
    assert events == [{"delete": "post_delete", "clear": "post_clear"}.get(operation, "post_remove")]
    events.clear()

    async def connect(pool, link, wrapper, sql, params, *, rows):
        result = await execute(pool, link, wrapper, sql, params, rows=rows)
        if sql.startswith("DELETE "):
            sent.append(sql)
            signal.connect(record, sender=sender)
        return result

    @api.get("/read")
    async def read():
        async def attempt():
            handoffs.clear()
            sent.clear()
            try:
                with pytest.raises(NotSupportedError, match="receiver connected"):
                    await getattr(target, f"a{operation}")(*args)
            finally:
                signal.disconnect(record, sender=sender)
            assert len(sent) == 1
            assert not handoffs and not events
            assert await owner.aexists()
            assert await tags.acount() == 2
            assert await comments.acount() == 4

        monkeypatch.setattr(async_orm._Pool, "_execute_on", connect)
        async with async_orm.atomic(pg.ALIAS):
            await attempt()
            assert await owner.aupdate(name="Still usable") == 1
        assert await authors.filter(name="Still usable").aexists()
        await authors.filter(name="Still usable").aupdate(name="Ada")
        await attempt()
        return {"ok": True}

    check(api)
