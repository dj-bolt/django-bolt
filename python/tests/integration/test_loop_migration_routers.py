"""A router can start handling relations after the first query."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import router
from django.test import override_settings

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct, test_loop_writes
from .test_loop_native import check

on_loop = pg.on_loop
writes = test_loop_writes.writes
handoffs = test_loop_direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_migration_router_allows_reads_and_writes_until_a_relation_hook_is_added(writes, handoffs):
    api = BoltAPI()
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    tag = Tag.objects.using(pg.ALIAS).get(name="django")
    rejected = Tag.objects.using(pg.ALIAS).get(name="rust")
    posts = BlogPost.objects.using(pg.ALIAS)
    checks = []

    class Migrations:
        def allow_migrate(self, db, app_label, **hints):
            raise AssertionError("A read or write checked a migration")

    policy = Migrations()

    def reject(left, right, **hints):
        checks.append((left, right, get_ident()))
        return False

    @api.get("/read")
    async def read():
        handoffs.clear()
        post = await posts.acreate(title="Test routing", content="text", author=author)
        post.title = "unsaved"
        await post.arefresh_from_db()
        assert post.title == "Test routing"
        assert post.author_id == author.pk
        tags = post.tags
        await tags.aadd(tag)
        assert not handoffs, handoffs
        policy.allow_relation = reject
        with pytest.raises(ValueError, match="Cannot add"):
            await tags.aadd(rejected)
        assert handoffs == ["add"]
        ((left, right, thread),) = checks
        assert left is rejected and right is post
        assert thread != get_ident()
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[policy]):
        # Use the same router that Django has already initialized.
        assert router.db_for_read(BlogPost, instance=author) == pg.ALIAS
        check(api)
    assert list(posts.get(title="Test routing").tags.all()) == [tag]
