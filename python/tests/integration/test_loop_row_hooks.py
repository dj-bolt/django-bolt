"""Keep Django's iterable hooks when PostgreSQL returns rows on the event loop."""

from __future__ import annotations

from functools import wraps
from operator import attrgetter, itemgetter

import pytest
from django.contrib.auth.models import User
from django.db import models
from django.db.models import query
from django.db.models.query import FlatValuesListIterable, ModelIterable, ValuesIterable, ValuesListIterable
from django.db.models.signals import post_init

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
users = pg.users
pytestmark = pytest.mark.postgres


@pytest.fixture
def loop_db(on_loop):
    """Let pg.users install Django's auth tables on the loop-enabled database."""
    return on_loop


class InvalidNamedRow(models.Model):
    _name = models.CharField(max_length=200, db_column="name")

    class Meta:
        app_label = "loop_row_hooks"
        managed = False
        db_table = Author._meta.db_table


def test_stock_user_with_abstract_bases_uses_native_reads(users):
    User.objects.using(pg.ALIAS).create(username="cy", email="cy@example.org", is_staff=True)
    fields = attrgetter(*(field.attname for field in User._meta.concrete_fields))
    expected = [fields(user) for user in User.objects.using(pg.ALIAS).order_by("username")]
    api = BoltAPI()

    @api.get("/users")
    async def read():
        with django_calls(User) as calls:
            source = User.objects.using(pg.ALIAS)
            first = await source.aget(pk=users["active"].pk)
            page = [user async for user in source.order_by("username")[1:3]]
        assert not calls, calls
        rows = [first, *page]
        assert [fields(user) for user in rows] == expected
        assert all(type(user) is User and user._state.db == pg.ALIAS and not user._state.adding for user in rows)
        return [user.username for user in rows]

    with TestClient(api) as client:
        response = client.get("/users")
        assert response.status_code == 200, response.text
        assert response.json() == ["ada", "bob", "cy"]


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_native_named_projections_match_django(on_loop):
    posts = BlogPost.objects.using(pg.ALIAS).order_by("id")
    fields = ("title", "pk", "author")
    expected = list(posts.values_list(*fields, named=True))
    default = list(posts.values_list(named=True))
    api = BoltAPI()

    @api.get("/posts")
    async def read():
        with django_calls(BlogPost) as calls:
            source = BlogPost.objects.using(pg.ALIAS).order_by("id")
            selected = source.values_list(*fields, named=True)
            rows = [row async for row in selected]
            assert rows == expected
            assert type(rows[0]) is type(expected[0])
            assert rows[0]._fields == fields
            assert (await selected.aget(pk=rows[0].pk)).author == expected[0].author
            assert [row async for row in selected.filter(pk__in=[])] == []
            streamed = [row async for row in source.values_list(named=True).aiterator(chunk_size=1)]
            assert streamed == default
            assert all(type(row) is type(default[0]) for row in streamed)
            assert streamed[0].author_id == default[0].author_id
        assert not calls, calls
        return [row.title for row in rows]

    with TestClient(api) as client:
        response = client.get("/posts")
        assert response.status_code == 200, response.text
        assert response.json() == [row.title for row in expected]


def test_invalid_named_fields_raise_even_for_empty_results(on_loop, loop_selects):
    with pytest.raises(ValueError) as error:
        list(InvalidNamedRow.objects.using(pg.ALIAS).values_list(named=True))
    api = BoltAPI()

    @api.get("/invalid")
    async def read():
        source = InvalidNamedRow.objects.using(pg.ALIAS)
        for fields in [(), ("_name",)]:
            named = source.values_list(*fields, named=True)
            for qs in (named, named.filter(pk__in=[]), named[:0]):
                with pytest.raises(ValueError) as regular:
                    [row async for row in qs]
                with pytest.raises(ValueError) as streaming:
                    [row async for row in qs.aiterator(chunk_size=1)]
                assert regular.value.args == streaming.value.args == error.value.args
            # Django checks whether it can reorder the slice before it starts the iterator.
            with pytest.raises(TypeError, match="slice"):
                await named[:1].afirst()
            with pytest.raises(TypeError, match="slice"):
                await named[:1].alast()
        assert not loop_selects
        return [await named.acount(), await named.aexists()]

    with TestClient(api) as client:
        response = client.get("/invalid")
        assert response.status_code == 200, response.text
        assert response.json() == [3, True]


def test_named_stream_keeps_its_row_class_after_factory_change(on_loop, monkeypatch):
    original = query.create_namedtuple_class
    calls = []

    @wraps(original)
    def create(*names):
        calls.append(names)
        return original(*names)

    api = BoltAPI()

    @api.get("/authors")
    async def read():
        qs = Author.objects.using(pg.ALIAS).order_by("name").values_list("name", named=True)
        names = []
        with monkeypatch.context() as patch:
            async for row in qs.aiterator(chunk_size=1):
                names.append(row.name)
                if len(names) == 1:
                    patch.setattr(query, "create_namedtuple_class", create)
            assert not calls
            assert (await qs.aget(name="Ada")).name == "Ada"
        return names

    with TestClient(api) as client:
        response = client.get("/authors")
        assert response.status_code == 200, response.text
        assert response.json() == ["Ada", "Bob", "Cy"]
    assert calls == [("name",)]


def test_wrapped_iterators_run_once_per_result(on_loop, loop_selects, monkeypatch):
    calls = []

    def install(iterable, name):
        original = iterable.__iter__

        @wraps(original)
        def wrapped(self):
            calls.append(iterable)
            for row in original(self):
                yield name(row).upper()

        monkeypatch.setattr(iterable, "__iter__", wrapped)

    install(ModelIterable, attrgetter("name"))
    install(ValuesIterable, itemgetter("name"))
    install(ValuesListIterable, itemgetter(0))
    install(FlatValuesListIterable, str)
    api = BoltAPI()

    @api.get("/authors")
    async def authors():
        qs = Author.objects.using(pg.ALIAS).order_by("name")
        results = (qs, qs.values("name"), qs.values_list("name"), qs.values_list("name", flat=True))
        return [[name async for name in result] for result in results]

    with TestClient(api) as client:
        response = client.get("/authors")
        assert response.status_code == 200, response.text
        assert response.json() == [["ADA", "BOB", "CY"]] * 4
    assert calls == [ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable]
    assert len(loop_selects) == 4


def test_receiver_connected_between_chunks_can_query_once_per_row(on_loop):
    calls = []

    def load_count(instance, **kwargs):
        calls.append(instance.name)
        instance.total = Author.objects.using(pg.ALIAS).count()

    api = BoltAPI()

    @api.get("/authors")
    async def authors():
        qs = Author.objects.using(pg.ALIAS).order_by("name")
        results = []
        try:
            async for author in qs.aiterator(chunk_size=1):
                results.append([author.name, getattr(author, "total", None)])
                if len(results) == 1:
                    post_init.connect(load_count, sender=Author)
        finally:
            post_init.disconnect(load_count, sender=Author)
        return results

    with TestClient(api) as client:
        response = client.get("/authors")
        assert response.status_code == 200, response.text
        assert response.json() == [["Ada", None], ["Bob", 3], ["Cy", 3]]
    assert calls == ["Bob", "Cy"]
