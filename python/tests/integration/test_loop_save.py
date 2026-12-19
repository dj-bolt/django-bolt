"""Single-object saves on an opt-in PostgreSQL worker."""

from __future__ import annotations

import threading
from datetime import date
from uuid import UUID, uuid4

import django
import pytest
from django.db import DatabaseError, IntegrityError, NotSupportedError, OperationalError, connections, models
from django.db.models.signals import post_init, post_save, pre_save
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_save, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_writes

on_loop = pg.on_loop
writes = test_loop_writes.writes
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_acreate_and_asave_state_routing_and_update_fields(writes):
    api = BoltAPI()

    @api.get("/save")
    async def save():
        authors = Author.objects.using(pg.ALIAS)
        obj = await authors.acreate(name="Jill", email="first@example.com")
        assert authors._for_write and obj.pk and obj.created_at
        assert obj._state.db == pg.ALIAS and not obj._state.adding
        if hasattr(authors, "_fetch_mode"):
            assert obj._state.fetch_mode == authors._fetch_mode
        obj.name = "New"
        obj.email = "second@example.com"
        assert await obj.asave(update_fields=["name"]) is None
        reread = await authors.aget(pk=obj.pk)
        assert (reread.name, reread.email) == ("New", "first@example.com")
        await obj.asave()
        assert (await authors.aget(pk=obj.pk)).email == obj.email
        post = BlogPost(author=obj, title="Changing")
        await post.asave(using=pg.ALIAS)
        assert post.pk and post.created_at and post.updated_at
        post.author_id = (await authors.aget(name="Ada")).pk
        await post.asave(update_fields=["author_id"])
        assert (await BlogPost.objects.using(pg.ALIAS).aget(pk=post.pk)).author_id == post.author_id
        assert [s.split()[0] for s in writes] == ["INSERT", "UPDATE", "UPDATE", "INSERT", "UPDATE"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/save").json() == {"ok": True}


def test_asave_missing_row_force_flags_and_validation(writes):
    api = BoltAPI()

    @api.get("/flags")
    async def flags():
        tag = Tag(pk=9123, name="new")
        error = getattr(Tag, "NotUpdated", DatabaseError)
        with pytest.raises(error, match="Forced update"):
            await tag.asave(force_update=True, using=pg.ALIAS)
        with pytest.raises(error, match="Save with update_fields"):
            await tag.asave(update_fields={"name"}, using=pg.ALIAS)
        assert tag._state.adding and tag._state.db is None
        await tag.asave(using=pg.ALIAS)
        assert tag.pk == 9123 and not tag._state.adding
        assert [s.split()[0] for s in writes] == ["UPDATE", "UPDATE", "UPDATE", "INSERT"]
        with pytest.raises(IntegrityError):
            await tag.asave(force_insert=True)
        with pytest.raises(ValueError, match="Cannot force both"):
            await tag.asave(force_insert=True, force_update=True)
        with pytest.raises(ValueError, match="primary key"):
            await Tag(name="new").asave(force_update=True, using=pg.ALIAS)
        with pytest.raises(ValueError, match="do not exist"):
            await tag.asave(update_fields=["missing"])
        with pytest.raises(ValueError, match="unsaved related object"):
            await BlogPost(author=Author(name="missing")).asave(using=pg.ALIAS)
        await tag.asave(update_fields=[])
        assert len(writes) == 5
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/flags").json() == {"ok": True}


def test_asave_and_acreate_route_with_django_hints(writes):
    hints_seen = []

    class Router:
        def db_for_write(self, model, **hints):
            hints_seen.append(hints)
            return pg.ALIAS

    api = BoltAPI()

    @api.get("/route")
    async def route():
        tag = await Tag.objects.acreate(name="routed")
        tag.name = "routed again"
        await tag.asave()
        assert hints_seen == [{}, {"instance": tag}]
        assert tag._state.db == pg.ALIAS and len(writes) == 2
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]), TestClient(api) as client:
        assert client.get("/route").json() == {"ok": True}


def test_save_hooks_overrides_and_deferred_models_keep_django_path(writes, monkeypatch):
    api = BoltAPI()
    events = []

    def receiver(signal, **kwargs):
        events.append((signal, threading.get_ident()))

    @api.get("/hooks")
    async def hooks():
        qs = Tag.objects.using(pg.ALIAS)
        for signal in (post_init, pre_save, post_save):
            signal.connect(receiver, sender=Tag)
        try:
            tag = await qs.acreate(name="from signal")
            await tag.asave()
            assert [s for s, _ in events] == [post_init, pre_save, post_save, pre_save, post_save]
            assert all(t != threading.get_ident() for _, t in events)
        finally:
            for signal in (post_init, pre_save, post_save):
                signal.disconnect(receiver, sender=Tag)

        partial = await qs.only("name").aget(pk=tag.pk)
        partial.name = "renamed"
        await partial.asave()
        assert (await qs.aget(pk=tag.pk)).name == "renamed"
        original = Tag.save

        def custom_save(obj, **kwargs):
            obj.name += "!"
            return original(obj, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Tag, "save", custom_save)
            await tag.asave()
            other = await qs.acreate(name="custom")
        assert (await qs.aget(pk=tag.pk)).name == "from signal!"
        assert other.name == "custom!"
        assert [sql.split()[0] for sql in writes] == ["INSERT", "UPDATE", "UPDATE", "UPDATE", "INSERT"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/hooks").json() == {"ok": True}


def test_acreate_and_asave_never_repeat_a_sent_statement(writes, monkeypatch):
    api = BoltAPI()
    insert = async_orm._Pool.insert
    command = async_orm._Pool.command

    async def lost_insert(*args):
        await insert(*args)
        raise OperationalError("lost insert")

    async def lost_update(*args):
        await command(*args)
        raise OperationalError("lost update")

    @api.get("/lost")
    async def lost():
        qs = Author.objects.using(pg.ALIAS)
        monkeypatch.setattr(async_orm._Pool, "insert", lost_insert)
        monkeypatch.setattr(async_orm._Pool, "command", lost_update)
        with pytest.raises(OperationalError, match="lost insert"):
            await qs.acreate(name="Inserted once")
        obj = await qs.aget(name="Inserted once")
        obj.name = "Updated once"
        with pytest.raises(OperationalError, match="lost update"):
            await obj.asave()
        assert (await qs.aget(pk=obj.pk)).name == obj.name
        assert len(writes) == 2
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/lost").json() == {"ok": True}


def test_save_paths_are_opt_in(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
        async_orm.configure()
        assert models.Model.asave is _orm_save._asave
        assert models.QuerySet.acreate is _orm_save._acreate


def test_custom_descriptor_and_callable_default_stay_on_thread(writes, monkeypatch):
    api = BoltAPI()

    def get_default():
        return Tag.objects.using(pg.ALIAS).values_list("name", flat=True).get(name="rust")

    class QueryingDescriptor:
        def __set__(self, obj, value):
            obj.__dict__["description"] = value + get_default()

        def __get__(self, obj, cls=None):
            return self if obj is None else obj.__dict__["description"]

    @api.get("/constructor")
    async def constructor():
        qs = Tag.objects.using(pg.ALIAS)
        with monkeypatch.context() as patch:
            patch.setattr(Tag, "description", QueryingDescriptor())
            obj = await qs.acreate(name="descriptor", description="query-")
            assert obj.description == "query-rust"
            await obj.asave()
        with monkeypatch.context() as patch:
            field = Tag._meta.get_field("description")
            patch.setattr(field, "default", get_default)
            patch.setattr(field, "_get_default", get_default)
            obj = await qs.acreate(name="default")
            assert obj.description == "rust"
        assert [sql.split()[0] for sql in writes] == ["INSERT", "UPDATE", "INSERT"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/constructor").json() == {"ok": True}


def test_positional_asave_preserves_django_version_behavior(writes):
    api = BoltAPI()

    @api.get("/positional")
    async def positional():
        tag = Tag(name="positional")
        if django.VERSION < (6, 0):
            with pytest.warns(DeprecationWarning, match="positional"):
                await tag.asave(True, False, pg.ALIAS)
            assert tag.pk and tag._state.db == pg.ALIAS
        else:
            with pytest.raises(TypeError):
                await tag.asave(True, False, pg.ALIAS)
        assert [sql.split()[0] for sql in writes] == (["INSERT"] if django.VERSION < (6, 0) else [])
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/positional").json() == {"ok": True}


@pytest.fixture
def saved_label(on_loop):
    with isolate_apps():

        class LabelQuerySet(models.QuerySet):
            def named(self, name):
                return self.filter(name=name)

        class LabelBase(models.Model):
            name = models.CharField(max_length=80, unique=True)
            token = models.UUIDField(default=uuid4)
            created = models.DateField(default=date.today)
            labels = LabelQuerySet.as_manager()

            class Meta:
                abstract = True
                app_label = "loop_save"

        class SavedLabel(LabelBase):
            class Meta:
                app_label = "loop_save"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(SavedLabel)
        yield SavedLabel


def test_abstract_model_with_query_helpers_and_factory_defaults(writes, saved_label):
    api = BoltAPI()

    @api.get("/abstract")
    async def abstract():
        labels = saved_label.labels.using(pg.ALIAS)
        before = date.today()
        obj = await labels.acreate(name="new")
        assert before <= obj.created <= date.today()
        assert obj.pk and isinstance(obj.token, UUID)
        obj.name = "changed"
        await obj.asave(update_fields=["name"])
        fetched = await labels.named("changed").aget()
        assert fetched.token == obj.token and fetched.created == obj.created
        assert [s.split()[0] for s in writes] == ["INSERT", "UPDATE"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/abstract").json() == {"ok": True}


def test_inherited_save_hooks_and_queryset_overrides_use_django(writes, saved_label, monkeypatch):
    api = BoltAPI()
    base = saved_label.__bases__[0]
    original = base.save
    threads = []

    def custom_save(obj, **kwargs):
        threads.append(threading.get_ident())
        obj.name = "hook-" + obj.name
        return original(obj, **kwargs)

    class CustomQuerySet(models.QuerySet):
        def create(self, **kwargs):
            return super().create(name="custom-" + kwargs["name"])

    @api.get("/overrides")
    async def overrides():
        with monkeypatch.context() as patch:
            patch.setattr(base, "save", custom_save)
            obj = await saved_label.labels.using(pg.ALIAS).acreate(name="once")
            assert obj.name == "hook-once"
            await obj.asave()
            assert obj.name == "hook-hook-once"
            assert len(threads) == 2 and threading.get_ident() not in threads
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await obj.asave()
            assert len(threads) == 2
        qs = CustomQuerySet(model=Tag, using=pg.ALIAS)
        assert (await qs.acreate(name="customized")).name == "custom-customized"
        assert [sql.split()[0] for sql in writes] == ["INSERT", "UPDATE", "INSERT"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/overrides").json() == {"ok": True}


def test_async_save_signal_can_query_without_replay_or_escaping_atomic(writes):
    api = BoltAPI()
    observed = []

    async def receiver(sender, instance, using, created, **kwargs):
        persisted = await sender.objects.using(using).aget(pk=instance.pk)
        observed.append((created, persisted.name))

    @api.get("/signals")
    async def signals():
        post_save.connect(receiver, sender=Tag)
        try:
            obj = await Tag.objects.using(pg.ALIAS).acreate(name="before")
            obj.name = "after"
            await obj.asave()
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await Tag.objects.using(pg.ALIAS).acreate(name="unsupported")
            assert observed == [(True, "before"), (False, "after")]
            assert [sql.split()[0] for sql in writes] == ["INSERT", "UPDATE"]
        finally:
            post_save.disconnect(receiver, sender=Tag)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/signals").json() == {"ok": True}
