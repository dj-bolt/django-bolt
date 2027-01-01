"""A query can use Rust hydration after Django builds its SELECT."""

from __future__ import annotations

import sys

import pytest
from django.db.models.signals import post_init

from django_bolt import BoltAPI, _core
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_django_query_can_build_related_rows_in_rust(on_loop, loop_selects):
    source = BlogPost.objects.using(pg.ALIAS)
    author = Author.objects.using(pg.ALIAS).get(name="Ada")
    source.create(author=author, title="More", content="text")
    # Build the query off the loop. Django owns the SELECT in every case.
    page = source.select_related("author").order_by("pk")
    expected = [[p.title, p.author.name] for p in page.all()]
    api = BoltAPI()

    @api.get("/page")
    async def read():
        built = []
        seen = []

        def profile(_frame, event, fn):
            if event == "c_call" and fn is getattr(_core, "_orm_related_rows", None):
                built.append(True)

        def observe(instance, **kwargs):
            seen.append(instance.name)

        previous = sys.getprofile()
        sys.setprofile(profile)
        try:
            rows = [p async for p in page]
            assert len(built) == 1
            assert [p async for p in page] == rows and len(built) == 1
            assert all(p._state.fields_cache["author"] is p.author for p in rows)
            assert all(p.author._state.db == pg.ALIAS and not p.author._state.adding for p in rows)
            ada = [p.author for p in rows if p.author.name == "Ada"]
            assert len(ada) >= 2 and ada[0] is not ada[1]
            post_init.connect(observe, sender=Author)
            try:
                assert [[p.title, p.author.name] async for p in page.all()] == expected
            finally:
                post_init.disconnect(observe, sender=Author)
            assert seen == [name for _, name in expected]
            assert len(built) == 1
            assert [[p.title, p.author.name] async for p in page.aiterator(chunk_size=8)] == expected
            assert len(built) == 2
        finally:
            sys.setprofile(previous)
        return [[p.title, p.author.name] for p in rows]

    with TestClient(api) as client:
        response = client.get("/page")
        assert response.status_code == 200, response.text
        assert response.json() == expected
    assert len(loop_selects) == 3
