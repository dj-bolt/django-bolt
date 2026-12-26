"""Django's fast delete eligibility and return values on a PostgreSQL worker."""

import pytest
from django.db import NotSupportedError, OperationalError, connections, models
from django.db.models.signals import post_delete
from django.test import override_settings

from django_bolt import BoltAPI, _orm_transaction, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Comment, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_writes

on_loop = pg.on_loop
writes = test_loop_writes.writes
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_fast_deletes_preserve_counts_and_state(writes):
    api = BoltAPI()
    label = pg.LoopProbe._meta.label

    @api.get("/delete")
    async def run():
        qs = pg._probes().filter(label="a").order_by("label").select_for_update()
        # The source query retains its clauses after deletion.
        assert await qs.adelete() == (1, {label: 1})
        assert qs.query.order_by == ("label",) and qs.query.select_for_update
        assert qs._for_write
        assert await qs.adelete() == (0, {})
        assert await qs.none().adelete() == (0, {})
        assert len(writes) == 2

        cached = pg._probes().filter(label="b")
        [obj] = [row async for row in cached]
        assert cached._result_cache == [obj]
        assert await cached.adelete() == (1, {label: 1})
        assert cached._result_cache is None and not cached._for_write
        assert await obj.adelete() == (0, {label: 0})
        assert obj.pk is None
        with pytest.raises(ValueError, match="can't be deleted"):
            await obj.adelete()
        assert len(writes) == 4 and all(sql.startswith("DELETE ") for sql in writes)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/delete").json() == {"ok": True}


def test_delete_router_respects_instance_hints_and_primary(writes):
    api = BoltAPI()
    hints = []

    class Router:
        def db_for_read(self, model, **kwargs):
            return "default"

        def db_for_write(self, model, **kwargs):
            hints.append(kwargs.get("instance"))
            return pg.ALIAS

    @api.get("/route")
    async def run():
        obj = await pg._probes().aget(label="a")
        assert (await obj.adelete())[0] == 1
        assert obj.pk is None and obj._state.db == pg.ALIAS
        assert (await pg.LoopProbe.objects.filter(label="b").adelete())[0] == 1
        assert hints == [obj, None]
        assert len(writes) == 2
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        assert client.get("/route").json() == {"ok": True}


def test_related_rows_receivers_and_overrides_use_django(writes):
    api = BoltAPI()
    seen = []

    def receive(sender, instance, using, **kwargs):
        seen.append((instance.label, using))

    class Custom(models.QuerySet):
        def delete(self):
            return 0, {"custom": 0}

    @api.get("/fallback")
    async def run():
        with pytest.raises(TypeError, match="limit"):
            await pg._probes()[:1].adelete()
        with pytest.raises(TypeError, match="values"):
            await pg._probes().values("label").adelete()
        assert await Custom(model=pg.LoopProbe, using=pg.ALIAS).adelete() == (0, {"custom": 0})
        assert (await pg._probes().filter(label="a").adelete())[0] == 1
        obj = await pg._probes().aget(label="b")
        assert (await obj.adelete())[0] == 1
        assert seen == [("a", pg.ALIAS), ("b", pg.ALIAS)]
        assert writes == []
        return {"ok": True}

    post_delete.connect(receive, sender=pg.LoopProbe)
    try:
        with TestClient(api) as client:
            assert client.get("/fallback").json() == {"ok": True}
    finally:
        post_delete.disconnect(receive, sender=pg.LoopProbe)


def test_delete_before_send_falls_back_but_lost_result_never_replays(writes, monkeypatch):
    api = BoltAPI()
    command = async_orm._Pool.command

    async def unavailable(*args):
        return None

    async def drop_result(*args):
        await command(*args)
        raise OperationalError("lost result")

    @api.get("/lost")
    async def run():
        obj = await pg._probes().aget(label="a")
        monkeypatch.setattr(async_orm._Pool, "command", drop_result)
        with pytest.raises(OperationalError, match="lost result"):
            await obj.adelete()
        assert obj.pk is not None and not await pg._probes().filter(label="a").aexists()
        monkeypatch.setattr(async_orm._Pool, "command", unavailable)
        assert (await pg._probes().filter(label="b").adelete())[0] == 1
        assert len(writes) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/lost").json() == {"ok": True}


def test_joined_delete_uses_django_compiler(writes):
    api = BoltAPI()
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    Comment.objects.using(pg.ALIAS).create(
        author=Author.objects.using(pg.ALIAS).get(name="Ada"),
        post=BlogPost.objects.using(pg.ALIAS).get(title="Loops"),
        text="test",
    )

    @api.get("/joined")
    async def run():
        qs = Comment.objects.using(pg.ALIAS).filter(author__name="Ada", post__title="Loops").select_related("post")
        assert await qs.adelete() == (1, {Comment._meta.label: 1})
        assert qs.query.select_related == {"post": {}}
        assert len(writes) == 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/joined").json() == {"ok": True}


def test_atomic_delete_rolls_back_instead_of_escaping_to_a_thread(writes):
    api = BoltAPI()

    @api.get("/atomic")
    async def run():
        with pytest.raises(NotSupportedError, match="fall back"):
            async with async_orm.atomic(pg.ALIAS):
                assert (await pg._probes().filter(label="a").adelete())[0] == 1
                assert not await pg._probes().filter(label="a").aexists()
                await Tag.objects.using(pg.ALIAS).filter(name="rust").adelete()
        assert await pg._probes().filter(label="a").aexists()
        assert await Tag.objects.using(pg.ALIAS).filter(name="rust").aexists()
        return {"ok": True}

    def receive(**kwargs):
        raise AssertionError("Must reject the delete before dispatching a receiver")

    post_delete.connect(receive, sender=Tag)
    try:
        with TestClient(api) as client:
            assert client.get("/atomic").json() == {"ok": True}
    finally:
        post_delete.disconnect(receive, sender=Tag)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_cascades_delete_only_through_rows_and_count_models(writes, monkeypatch):
    api = BoltAPI()
    through = BlogPost.tags.through
    sent = []
    execute = _orm_transaction.Transaction.execute

    async def record(tx, sql, params=None):
        sent.append(sql)
        return await execute(tx, sql, params)

    monkeypatch.setattr(_orm_transaction.Transaction, "execute", record)

    @api.get("/cascade")
    async def run():
        tags = Tag.objects.using(pg.ALIAS)
        rust = tags.filter(name="rust")
        [stale] = [obj async for obj in rust]
        assert await rust.adelete() == (4, {through._meta.label: 3, Tag._meta.label: 1})
        assert rust._result_cache is None and stale.pk is not None
        assert await rust.adelete() == (0, {})
        assert await rust.none().adelete() == (0, {})
        assert len(sent) == 2 and all(sql.startswith("DELETE ") for sql in sent)
        obj = await tags.aget(name="django")
        assert await obj.adelete() == (3, {through._meta.label: 2, Tag._meta.label: 1})
        assert obj.pk is None
        assert await stale.adelete() == (0, {})
        assert stale.pk is None and len(sent) == 6
        assert await BlogPost.objects.using(pg.ALIAS).acount() == 3
        assert not await through.objects.using(pg.ALIAS).aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/cascade").json() == {"ok": True}


def test_cascade_rolls_back_all_rows_and_never_replays_after_send(writes, monkeypatch):
    api = BoltAPI()
    execute = _orm_transaction.Transaction.execute
    through = BlogPost.tags.through
    sent = []

    async def fail_after_child(tx, sql, params=None):
        sent.append(sql)
        await execute(tx, sql, params)
        raise NotSupportedError("failed after child")

    @api.get("/rollback")
    async def run():
        tags = Tag.objects.using(pg.ALIAS)
        links = through.objects.using(pg.ALIAS)
        tag = await tags.aget(name="rust")
        with monkeypatch.context() as patch:
            patch.setattr(_orm_transaction.Transaction, "execute", fail_after_child)
            with pytest.raises(NotSupportedError, match="failed after child"):
                await tag.adelete()
        assert len(sent) == 1 and through._meta.db_table in sent[0]
        assert tag.pk is not None
        assert await links.acount() == 5
        with pytest.raises(ValueError, match="abort"):
            async with async_orm.atomic(pg.ALIAS):
                assert (await tags.filter(name="rust").adelete())[0] == 4
                assert await links.acount() == 2
                raise ValueError("abort")
        assert await tags.filter(name="rust").aexists()
        assert await links.acount() == 5
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/rollback").json() == {"ok": True}


def test_cascade_routing_and_batched_primary_keys(writes):
    api = BoltAPI()
    hints = []
    Tag.objects.using(pg.ALIAS).bulk_create([Tag(name=f"large-{i}") for i in range(105)])

    class Router:
        def db_for_read(self, model, **kwargs):
            return "default"

        def db_for_write(self, model, **kwargs):
            hints.append(kwargs.get("instance"))
            return pg.ALIAS

    @api.get("/batches")
    async def run():
        async with async_orm.atomic(pg.ALIAS):
            qs = Tag.objects.filter(name__startswith="large-")
            assert await qs.adelete() == (105, {Tag._meta.label: 105})
            obj = await Tag.objects.using(pg.ALIAS).aget(name="django")
            assert (await obj.adelete())[0] == 3
            assert hints == [None, obj]
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        assert client.get("/batches").json() == {"ok": True}
    assert not Tag.objects.using(pg.ALIAS).filter(name__startswith="large-").exists()


def test_fk_and_many_to_many_share_one_delete_plan_and_honor_child_signals(writes):
    api = BoltAPI()
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    posts = BlogPost.objects.using(pg.ALIAS)
    comments = Comment.objects.using(pg.ALIAS)
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    for post in posts.order_by("title"):
        comments.create(author=author, post=post, text=post.title)
    seen = []

    def receive(sender, instance, using, **kwargs):
        seen.append((instance.text, using))

    @api.get("/children")
    async def run():
        async with async_orm.atomic(pg.ALIAS):
            counts = await posts.filter(title="Loops").adelete()
            assert counts == (
                4,
                {Comment._meta.label: 1, BlogPost.tags.through._meta.label: 2, BlogPost._meta.label: 1},
            )
            assert await comments.acount() == 2
        post_delete.connect(receive, sender=Comment)
        try:
            qs = posts.filter(title="Pools")
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError, match="fall back"):
                    await qs.adelete()
                assert await qs.aexists()
            assert (await qs.adelete())[0] == 4
            assert seen == [("Pools", pg.ALIAS)]
        finally:
            post_delete.disconnect(receive, sender=Comment)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/children").json() == {"ok": True}
