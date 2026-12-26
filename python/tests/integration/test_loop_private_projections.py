"""Concrete Django projections retain their own aliases, order, and iterator semantics."""

from __future__ import annotations

import pytest
from django.db import connections
from django.db.models import Count, Exists, F, OuterRef
from django.db.models.query import ValuesIterable
from django.db.models.sql.compiler import PositionRef

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_columns as columns
from . import test_loop_native_partial as partial
from .test_loop_native import check

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
entries = columns.entries
sample = partial.sample


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_concrete_projection_rows(on_loop):
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-title")
    flat = posts.values_list("title", flat=True)
    pairs = posts.values_list("title", "author_id")
    named = posts.values_list("author", "title", named=True)
    selected = posts.values("title", "author_id")
    everyone = Author.objects.using(pg.ALIAS).values("pk", "name")
    expected = [rows.first() for rows in (flat, pairs, named, selected)]
    ada = everyone.get(name="Ada")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, row in zip((flat, pairs, named, selected), expected, strict=True):
            result = await rows.afirst()
            assert type(result) is type(row) and result == row
            assert rows._result_cache is None
        assert tuple(await selected.afirst()) == ("title", "author_id")
        assert (await named[1:].afirst()).title == "Loops"
        assert (await named.alast()).author == ada["pk"]
        assert await flat[1:2].aget() == "Loops"
        assert await pairs.aget(title="Lanes") == ("Lanes", ada["pk"])
        assert await everyone.aget(name="Ada") == ada
        assert await flat.acount() == 3
        assert not await flat[3:].aexists()
        with pytest.raises(BlogPost.MultipleObjectsReturned):
            await selected.aget()
        return {"ok": True}

    check(api)


def test_concrete_projection_sql_and_types(on_loop):
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=1, title__gt="A%_")
    authors = Author.objects.using(pg.ALIAS).filter(pk__lte=99)
    prepared = [
        posts.values("author", "author_id", "pk").order_by("-author_id", "title")[1:7],
        posts.filter(author_id=1).values_list("title", "author_id", named=True).order_by("title")[:1],
        posts.values_list("author", flat=True).order_by("pk").reverse(),
        posts.values_list("pk", flat=True),
        posts.values(),
        authors.values_list(named=True).order_by("name"),
        authors.values("name", "pk").order_by("-name", "id")[1:],
        Author.objects.using(pg.ALIAS).values_list("name", flat=True).order_by("name"),
    ]
    expected = [rows.query.get_compiler(using=pg.ALIAS).as_sql() for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (sql, params) in zip(prepared, expected, strict=True):
            query = rows.query
            snapshot = vars(query).copy()
            compiled = _orm_native.compile_select(rows, connections[pg.ALIAS], "all", private=True)
            assert compiled is not None, (rows._fields, sql)
            statement, values, shape = compiled
            assert (statement, values) == (sql, params)
            assert tuple(map(type, values)) == tuple(map(type, params))
            assert getattr(shape, "_fields", shape) == query.values_select
            assert rows.query is query and vars(query) == snapshot
            assert rows._result_cache is None
        return {"ok": True}

    check(api)


def test_concrete_projection_reuses_a_column_after_a_correlated_aggregate(on_loop, monkeypatch):
    posts = BlogPost.objects.using(pg.ALIAS)
    same_post = posts.filter(pk=OuterRef("pk"))
    matching = posts.filter(Exists(same_post)).annotate(post_key=F("pk"))
    assert matching.aggregate(total=Count("post_key")) == {"total": 3}
    rows = posts.values_list("pk", flat=True).order_by("pk")
    expected = rows.query.get_compiler(using=pg.ALIAS).as_sql()
    first = rows.first()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        compiled = _orm_native.compile_select(rows, connections[pg.ALIAS], "all", private=True)
        assert compiled is not None and compiled[:2] == expected
        assert await rows.afirst() == first
        with monkeypatch.context() as patch:
            patch.setitem(vars(rows.query.select[0]), "as_postgresql", lambda _compiler, _connection: ("-17", ()))
            assert await rows.afirst() == -17
        assert await rows.afirst() == first
        return {"ok": True}

    check(api)


def test_concrete_projections_follow_live_columns_and_ordering_hooks(on_loop, monkeypatch):
    people = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
    rows = people.values("name", "email")
    calls = []
    api = BoltAPI()

    def by_length(self, compiler, connection):
        calls.append(self.ordinal)
        return 'LENGTH("name")', ()

    @api.get("/read")
    async def read():
        assert (await rows.afirst())["name"] == "Ada"
        with monkeypatch.context() as patch:
            patch.setattr(PositionRef, "as_postgresql", by_length, raising=False)
            assert (await rows.afirst())["name"] == "Cy"
            assert calls == [1]
        with monkeypatch.context() as patch:
            patch.setattr(ValuesIterable, "__iter__", lambda _self: iter([{"name": "replacement"}]))
            assert await rows.afirst() == {"name": "replacement"}
        # A direct edit to the shared Query must not reuse fields from the QuerySet.
        rows.query.selected = {"email": 1, "name": 0}
        assert tuple(await rows.afirst()) == ("email", "name")
        rows.query.selected = {"name": 1, "email": 0}
        assert (await rows.afirst())["name"] == "ada@example.com"
        return {"ok": True}

    check(api)


def test_projected_private_reads_use_live_converters(entries, sample):
    # Only the selected fields can run converters. Standard JSON goes
    # through the normal row builder, while a custom decoder stays on Django.
    mixed = partial.Mixed.objects.using(pg.ALIAS).filter(score__gte=3)
    plain = mixed.values("code", "owner_id")
    custom = mixed.values_list("payload", flat=True)
    items = columns.Entry.objects.using(entries.db).order_by("pk")
    projected = items.filter(pk__gt=0).values_list("part", "pk", "data", named=True)
    all_columns = items.filter(pk__gt=0).values()
    expected = list(projected.all())
    decoded = list(all_columns.all())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        wrapper = connections[pg.ALIAS]
        for rows in (projected, plain, all_columns):
            compiled = _orm_native.compile_select(rows, wrapper, "all", private=True)
            assert compiled is not None, rows._fields
            sql, params = rows.query.get_compiler(connection=wrapper).as_sql()
            assert compiled[:2] == (sql, params)
            assert tuple(map(type, compiled[1])) == tuple(map(type, params))
        assert await plain.afirst() == {"code": "blue", "owner_id": sample[1].owner_id}
        assert await projected.afirst() == expected[0]
        assert await projected[1:2].aget() == expected[1]
        assert await all_columns.alast() == decoded[-1]
        assert not partial.decodes
        assert await custom.afirst() == {"color": "b", "decoded": True}
        assert len(partial.decodes) == 1
        return {"ok": True}

    check(api)
