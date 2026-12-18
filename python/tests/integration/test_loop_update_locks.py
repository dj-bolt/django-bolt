"""An UPDATE only checks SELECT locks on queries that still select rows."""

from __future__ import annotations

import asyncio

import pytest
from django.db.models import Subquery
from django.db.transaction import TransactionManagementError
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_update_only_locks_rows_read_by_nested_selects(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        posts = BlogPost.objects.using(pg.ALIAS)
        tags = Tag.objects.using(pg.ALIAS)
        author = await authors.aget(name="Ada")
        with compiled_natively():
            assert await tags.filter(name="rust").select_for_update(nowait=True).aupdate(description="ready") == 1
            # Django trims the author join when it only needs author_id.
            assert await posts.filter(author=author).select_for_update().aupdate(content="ready") == 2
        joined = posts.filter(author__name="Ada").select_for_update()
        source = tags.filter(name="rust").select_for_update()
        target = tags.filter(name="django").select_for_update()
        value = Subquery(source.values("description")[:1])
        with pytest.raises(TransactionManagementError, match="outside of a transaction"):
            await joined.aupdate(content="unlocked")
        with pytest.raises(TransactionManagementError, match="outside of a transaction"):
            await target.aupdate(description=value)

        locked = asyncio.Event()
        inspected = asyncio.Event()

        async def writer():
            async with async_orm.atomic(pg.ALIAS):
                assert await joined.aupdate(content="joined") == 2
                assert await target.aupdate(description=value) == 1
                locked.set()
                await inspected.wait()

        async def observer():
            await locked.wait()
            async with async_orm.transaction(pg.ALIAS) as other:
                for selected in (authors.filter(pk=author.pk), tags.filter(name="rust")):
                    assert await other.all(selected.select_for_update(skip_locked=True)) == []
            inspected.set()

        with compiled_natively():
            async with asyncio.timeout(10), asyncio.TaskGroup() as group:
                group.create_task(writer())
                group.create_task(observer())
        assert await posts.filter(content="joined").acount() == 2
        assert (await tags.aget(name="django")).description == "ready"
        return {"ok": True}

    check(api)
