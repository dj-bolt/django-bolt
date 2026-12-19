"""Live overrides installed after Django builds the manager or opens a connection."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db.backends.signals import connection_created
from django.db.models import ForeignKey, ForeignObject, QuerySet

from django_bolt import BoltAPI, async_orm
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize(
    ("method", "hook"),
    [
        ("aget_or_create", "using"),
        ("aupdate_or_create", "using"),
        ("aupdate_or_create", "select_for_update"),
    ],
)
def test_scoped_upsert_rechecks_cloning_hooks_before_binding(statements, monkeypatch, method, hook):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    original = getattr(QuerySet, hook)
    calls = []

    def track(qs, *args, **kwargs):
        if qs.model is Tag:
            calls.append(get_ident())
        return original(qs, *args, **kwargs)

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:

            def install(connection, **kwargs):
                if connection.alias == pg.ALIAS:
                    patch.setattr(QuerySet, hook, track)

            connection_created.connect(install)
            try:
                tag, created = await getattr(tags, method)(name="rust")
                assert getattr(QuerySet, hook) is track
                assert tag.name == "rust" and not created and tag._state.db == pg.ALIAS
            finally:
                connection_created.disconnect(install)
        # The scoped QuerySet was already bound. Django only acquires the
        # update lock, once, when running update_or_create().
        assert len(calls) == (1 if hook == "select_for_update" else 0)
        assert get_ident() not in calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
@pytest.mark.parametrize("hook", ["_extract_model_params", "create"])
def test_missing_upsert_observes_hooks_attached_during_lookup(statements, monkeypatch, method, hook):
    api = BoltAPI()
    tags = Tag.objects.using(pg.ALIAS)
    send = async_orm._send
    calls = []

    def reject(*args, **kwargs):
        calls.append(get_ident())
        raise PermissionError("blocked insert")

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:

            async def attach(statement, wrapper, sql, params):
                await send(statement, wrapper, sql, params)
                if sql.startswith("SELECT") and Tag._meta.db_table in sql:
                    patch.setattr(QuerySet, hook, reject)

            patch.setattr(async_orm, "_send", attach)
            with pytest.raises(PermissionError, match="blocked insert"):
                await getattr(tags, method)(name="missing")
        assert len(calls) == 1 and get_ident() not in calls
        return {"ok": True}

    check(api)
    assert not tags.filter(name="missing").exists()


@pytest.mark.parametrize("owner", [ForeignObject, ForeignKey])
def test_many_uses_django_for_overridden_relation_keys(statements, monkeypatch, owner):
    api = BoltAPI()
    tags = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags
    tag = Tag.objects.using(pg.ALIAS).get(name="django")
    original = owner.get_instance_value_for_fields
    calls = []

    def extract(instance, fields):
        if type(instance) is Tag:
            calls.append(get_ident())
        return original(instance, fields)

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(owner, "get_instance_value_for_fields", staticmethod(extract))
            await tags.aadd(tag)
            await tags.aremove(tag)
            await tags.aset([tag])
            new = await tags.acreate(name="new")
        assert calls and get_ident() not in calls
        assert {obj async for obj in tags.all()} == {tag, new}
        return {"ok": True}

    check(api)
