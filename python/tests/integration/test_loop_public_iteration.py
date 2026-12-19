"""Public lists retain the same Django Query and live predicates after iteration."""

from __future__ import annotations

import pytest
from django.db.models.sql.compiler import PositionRef

from django_bolt import BoltAPI
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_concrete_list_keeps_cached_rows_and_shared_lookups(on_loop):
    people = Author.objects.using(pg.ALIAS).filter(name__in=["Ada", "Bob"]).order_by("name")
    first = people[:1]
    projected = people.values("name", "email")
    flat = people.values_list("name", flat=True)
    original = first.query
    lookup = people.query.where.children[0]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        await Author.objects.using(pg.ALIAS).aexists()
        (ada,) = [person async for person in first]
        assert ada.name == "Ada"
        assert first.query is original and first.query.where.children[0] is lookup
        assert [row["name"] async for row in projected.all()] == ["Ada", "Bob"]
        lookup.rhs[:] = ["Cy"]
        assert [person.name async for person in people[:1]] == ["Cy"]
        assert [row["name"] async for row in projected[:1]] == ["Cy"]
        assert [name async for name in flat.all()] == ["Cy"]
        assert [person async for person in first] == [ada]
        assert await people.ain_bulk([ada.pk]) == {}
        lookup.rhs[:] = ["Ada"]
        assert await people.ain_bulk([ada.pk]) == {ada.pk: ada}
        assert people._result_cache is projected._result_cache is None
        return {"ok": True}

    check(api)


def test_concrete_values_slice_observes_late_ordering_hook(on_loop, monkeypatch):
    people = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name").values("name", "email")
    calls = []
    api = BoltAPI()

    def length(self, compiler, connection):
        calls.append(self.ordinal)
        return 'LENGTH("name")', ()

    @api.get("/read")
    async def read():
        assert [row["name"] async for row in people[:1]] == ["Ada"]
        with monkeypatch.context() as patch:
            patch.setattr(PositionRef, "as_postgresql", length, raising=False)
            assert [row["name"] async for row in people[:1]] == ["Cy"]
            assert calls == [1]
        assert [row["name"] async for row in people[:1]] == ["Ada"]
        return {"ok": True}

    check(api)
