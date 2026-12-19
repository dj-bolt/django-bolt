"""Query construction and clone isolation on the PostgreSQL event loop."""

from __future__ import annotations

import asyncio

import pytest
from django.core.exceptions import FieldError
from django.db.models import F, Q, QuerySet
from django.db.models.sql.query import Query

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import django_calls

loop_selects = pg.loop_selects
on_loop = pg.on_loop

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize("hooks", [False, True])
def test_private_reads_respect_query_construction_hooks(on_loop, loop_selects, monkeypatch, hooks):
    api = BoltAPI()
    clones = []
    filters = []
    clone = QuerySet._clone
    add_q = Query.add_q

    def track_clone(qs):
        if qs.model is Author:
            clones.append(qs)
        return clone(qs)

    def track_filter(self, *args, **kwargs):
        if self.model is Author:
            filters.append(self)
        return add_q(self, *args, **kwargs)

    if hooks:
        monkeypatch.setattr(QuerySet, "_clone", track_clone)
        monkeypatch.setattr(Query, "add_q", track_filter)

    @api.get("/private")
    async def private():
        authors = Author.objects.using(pg.ALIAS).all()
        clones.clear()
        with django_calls(Author) as calls:
            first, last, earliest, latest, bob = await asyncio.gather(
                authors.afirst(),
                authors.alast(),
                authors.aearliest("-name"),
                authors.alatest("-name"),
                authors.aget(name="Bob"),
            )
            assert [a.name for a in (first, last, earliest, latest, bob)] == ["Ada", "Cy", "Cy", "Ada", "Bob"]
            assert await authors.acontains(bob)
        assert len(loop_selects) == 6
        if hooks:
            # A replacement add_q() can change the visible rows. Both get()
            # and contains() must honor it, each on its own private clone.
            assert len(clones) == 6 and all(qs is authors for qs in clones)
            assert len(filters) == 2 and filters[0] is not filters[1]
            assert all(query is not authors.query for query in filters)
        else:
            assert not calls
        assert not authors.query.where and not authors.query.is_sliced
        assert not authors.ordered and authors._result_cache is None
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/private").json() == {"ok": True}


def test_direct_filter_keeps_django_semantics(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/filters")
    async def filters():
        authors = Author.objects.using(pg.ALIAS)
        ada = await authors.aget(name="Ada")
        assert await authors.aget(pk=str(ada.pk)) == ada
        assert await authors.aget(id=ada.pk) == ada
        with pytest.raises(ValueError, match="expected a number"):
            await authors.aget(pk="invalid")
        with pytest.raises(Author.DoesNotExist):
            await authors.aget(pk=None)
        with pytest.raises(Author.DoesNotExist):
            await authors.aget(name="Ada' OR TRUE --")
        with pytest.raises(FieldError):
            await authors.aget(misspelled=1)
        with pytest.raises(TypeError, match="Cannot filter"):
            await authors[:1].aget(name="Ada")
        candidates = authors.filter(Q(name="Ada") | Q(name="Cy"))
        assert await candidates.aget(name="Ada") == ada
        assert await candidates.acontains(ada)
        assert not await candidates.acontains(await authors.aget(name="Bob"))
        assert [a.name async for a in candidates.order_by("name")] == ["Ada", "Cy"]
        assert await authors.aget(Q(pk=ada.pk), name=F("name")) == ada
        assert await authors.aget(name__iexact="ada") == ada
        assert await authors.aget(name="Ada", email="ada@example.com") == ada
        assert await pg._posts().aget(author__name="Bob") == await pg._posts().aget(title="Pools")
        assert (await pg._posts().aget(author_id=ada.pk, published=True)).title == "Loops"
        assert not authors.query.is_sliced and not authors.query.where
        assert len(loop_selects) >= 15
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/filters").json() == {"ok": True}


def test_cached_unordered_first_still_reads_by_primary_key_on_loop(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/cached")
    async def cached():
        authors = Author.objects.using(pg.ALIAS)
        cached_rows = [author async for author in authors]
        first = await authors.afirst()
        assert first == min(cached_rows, key=lambda author: author.pk)
        assert all(first is not author for author in cached_rows)
        assert len(loop_selects) == 2
        assert b"ORDER BY" in loop_selects[-1][1]
        assert not authors.ordered
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/cached").json() == {"ok": True}
