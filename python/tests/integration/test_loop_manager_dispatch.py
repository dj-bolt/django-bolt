"""Bound and prebuilt manager reads must see the same relation predicate."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db.models import Max, Q
from django.test.utils import register_lookup

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("prebuilt", [False, True])
def test_related_read_terminals(on_loop, handoffs, prebuilt):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    tag = Tag.objects.using(pg.ALIAS).get(name="rust")
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    pairs = ((post.tags, tag), (tag.posts, post), (author.posts, post))
    expected = [list(manager.order_by("pk")) for manager, _ in pairs]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (manager, item), rows in zip(pairs, expected, strict=True):

            def method(name, manager=manager):
                return sync_to_async(getattr(manager.all() if prebuilt else manager, name))

            handoffs.clear()
            assert await method("get")(Q(pk=item.pk)) == item
            assert await method("contains")(item)
            assert await method("in_bulk")([item.pk]) == {item.pk: item}
            assert await method("aggregate")(top=Max("pk")) == {"top": rows[-1].pk}
            assert await method("earliest")("pk") == rows[0]
            assert await method("latest")("pk") == rows[-1]
            assert not handoffs, handoffs
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("prebuilt", [False, True])
def test_related_read_custom_aggregate(on_loop, handoffs, prebuilt):
    manager = BlogPost.objects.using(pg.ALIAS).get(title="Loops").tags
    expected = manager.aggregate(top=Max("pk"))
    calls = []

    class CustomMax(Max):
        def resolve_expression(self, *args, **kwargs):
            calls.append(get_ident())
            return super().resolve_expression(*args, **kwargs)

    api = BoltAPI()

    @api.get("/read")
    async def read():
        source = manager.all() if prebuilt else manager
        handoffs.clear()
        assert await sync_to_async(source.aggregate)(top=CustomMax("pk")) == expected
        assert calls and get_ident() not in calls
        assert handoffs == ["aggregate"]
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("related", [False, True])
@pytest.mark.parametrize(("name", "key"), [("contains", "pk"), ("in_bulk", "pk"), ("in_bulk", "name"), ("get", "pk")])
def test_direct_membership_respects_registered_lookups(on_loop, handoffs, related, name, key):
    tags = Tag.objects.using(pg.ALIAS)
    source = BlogPost.objects.using(pg.ALIAS).get(title="Loops").tags if related else tags
    tag = tags.get(name="rust")
    field = Tag._meta.pk if key == "pk" else Tag._meta.get_field(key)
    calls = []

    class Custom(field.get_lookup("in" if name == "in_bulk" else "exact")):
        def get_prep_lookup(self):
            calls.append(get_ident())
            return super().get_prep_lookup()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        method = sync_to_async(getattr(source, name))
        value = getattr(tag, key)

        async def verify():
            if name == "contains":
                assert await method(tag)
            elif name == "get":
                assert await method(Q(pk=value)) == tag
            else:
                assert await method([value], field_name=key) == {value: tag}

        await verify()
        handoffs.clear()
        with register_lookup(field, Custom):
            await verify()
        assert calls and get_ident() not in calls
        assert handoffs == [name]
        return {"ok": True}

    check(api)
