"""Joined predicates on existing QuerySets still use Django's live join semantics."""

from __future__ import annotations

import pytest
from django.db import connections, models
from django.db.models.lookups import Exact
from django.test import override_settings
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def _posts():
    return (
        BlogPost.objects.using(pg.ALIAS)
        .filter(author__name__in=["Ada", "Bob", "Cy"])
        .select_related("author")
        .order_by("pk")
    )


def _post(row):
    assert "author" in row._state.fields_cache
    return row.title, row.author_id, row.author.pk, row.author.name, row.author._state.db


def test_joined_terminals_reread_prepared_rhs_and_only_resolve_new_lookups(on_loop):
    posts = _posts()
    query = posts.query
    refs = query.alias_refcount.copy()
    lookup = query.where.children[0]
    old = posts.filter(author__name="Ada")
    expected = [_post(obj) for obj in _posts()]
    calls = []
    api = BoltAPI()

    class Rewrite(Exact):
        def as_sql(self, compiler, connection):
            calls.append(self.rhs)
            return Exact(self.lhs, "Bob").as_sql(compiler, connection)

    @api.get("/read")
    async def read():
        assert _post(await posts.aget(pk=2)) == expected[1]
        assert _post(await posts.afirst()) == expected[0]
        assert _post(await posts.alast()) == expected[2]
        assert _post(await posts.aearliest("author__name", "pk")) == expected[0]
        assert _post(await posts.alatest("author__name", "pk")) == expected[2]
        assert _post(await posts.aget(author__name="Bob")) == expected[2]
        with pytest.raises(BlogPost.MultipleObjectsReturned):
            await posts.aget()
        with register_lookup(Author._meta.get_field("name"), Rewrite):
            # Already resolved lookups stay unchanged. A later get() resolves its own predicate.
            assert _post(await old.afirst()) == expected[0]
            assert not calls
            assert _post(await posts.aget(author__name="Ada")) == expected[2]
            assert calls == ["Ada"]
        lookup.rhs[:] = ["Bob"]
        assert _post(await posts.aget()) == expected[2]
        assert await old.afirst() is None
        lookup.rhs.clear()
        with pytest.raises(BlogPost.DoesNotExist):
            await posts.aget()
        assert posts.query is query
        assert query.alias_refcount == refs
        assert query.where.children[0] is lookup
        assert posts._result_cache is old._result_cache is None
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("mutation", ["fields", "restriction", "custom_sql"])
def test_joined_terminals_observe_late_join_changes(on_loop, monkeypatch, mutation, native):
    posts = _posts()
    table = Author._meta.db_table
    name = Author._meta.get_field("name")

    def change(patch, query):
        join = query.alias_map[table]
        if mutation == "fields":
            # Keep join_cols intact. Django uses join_fields to generate ON.
            patch.setattr(join, "join_fields", ((BlogPost._meta.pk, Author._meta.pk),))
        elif mutation == "restriction":
            patch.setattr(join, "filtered_relation", Exact(name.get_col(table), "Bob"))
        else:
            compile_join = join.as_sql

            def only_bob(compiler, connection):
                sql, params = compile_join(compiler, connection)
                condition, other = compiler.compile(Exact(name.get_col(table), "Bob"))
                return f"{sql} AND {condition}", (*params, *other)

            patch.setattr(join, "as_sql", only_bob)

    expected = _post(_posts().get(pk=2))
    reference = _posts()
    with monkeypatch.context() as patch:
        change(patch, reference.query)
        changed = [_post(row) for row in reference]
    original = [_post(row) for row in _posts()]
    assert changed != original
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [_post(row) async for row in posts.all()] == original
        assert _post(await posts.aget(pk=2)) == expected
        with monkeypatch.context() as patch:
            change(patch, posts.query)
            assert [_post(row) async for row in posts.all()] == changed
            assert _post(await posts.afirst()) == changed[0]
            assert _post(await posts.alast()) == changed[-1]
            if mutation == "fields":
                assert _post(await posts.aget(pk=2)) == changed[1]
            else:
                with pytest.raises(BlogPost.DoesNotExist):
                    await posts.aget(pk=2)
        assert _post(await posts.aget(pk=2)) == expected
        assert [_post(row) async for row in posts.all()] == original
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_NATIVE=native):
        check(api)


@isolate_apps("tests")
def test_nested_joined_terminals_bind_to_the_selected_path(on_loop):
    class Region(models.Model):
        code = models.IntegerField(unique=True)
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Publisher(models.Model):
        region = models.ForeignKey(Region, to_field="code", db_column="area code", on_delete=models.CASCADE)
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Shelf(models.Model):
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Book(models.Model):
        publisher = models.ForeignKey(Publisher, on_delete=models.CASCADE)
        shelf = models.OneToOneField(Shelf, on_delete=models.CASCADE)
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Region, Publisher, Shelf, Book):
            editor.create_model(model)
    for i in range(1, 4):
        # All codes overlap real PKs, but point to a different row.
        region = Region.objects.using(pg.ALIAS).create(code=i % 3 + 1, rank=i * 10)
        publisher = Publisher.objects.using(pg.ALIAS).create(region=region, rank=i + 3)
        shelf = Shelf.objects.using(pg.ALIAS).create(rank=-i)
        Book.objects.using(pg.ALIAS).create(publisher=publisher, shelf=shelf, rank=i)

    def query():
        # Filter in a different order from the selected model fields.
        return (
            Book.objects.using(pg.ALIAS)
            .filter(shelf__rank__lt=0)
            .filter(publisher__region__rank__range=(10, 20))
            .filter(rank__in=[1, 2, 3], publisher__rank__gte=4)
            .select_related("publisher__region", "shelf")
            .order_by("shelf__rank")
        )

    def record(book):
        assert {"publisher", "shelf"} <= book._state.fields_cache.keys()
        assert "region" in book.publisher._state.fields_cache
        assert book.shelf.book is book
        return (
            book.pk,
            book.rank,
            book.publisher.rank,
            book.publisher.region.pk,
            book.publisher.region_id,
            book.shelf.rank,
        )

    expected = [record(book) for book in query()]
    assert len(expected) == 2
    books = query()
    by_pk = books.order_by("pk")
    expected_by_pk = sorted(expected)
    aliases = list(by_pk.query.alias_map)
    counts = by_pk.query.alias_refcount.copy()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert record(await books.afirst()) == expected[0]
        assert record(await books.alast()) == expected[1]
        assert record(await books.aget(publisher__region__rank=20)) == expected[0]
        assert record(await books.aearliest("publisher__region__rank")) == expected[1]
        assert record(await books.alatest("publisher__rank")) == expected[0]
        assert [record(book) async for book in by_pk[:1]] == expected_by_pk[:1]
        assert [record(book) async for book in by_pk] == expected_by_pk
        assert list(by_pk.query.alias_map) == aliases
        assert by_pk.query.alias_refcount == counts
        assert books._result_cache is None
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_prebuilt_unselected_joins_keep_membership_and_distinguish_repeated_models(on_loop):
    class Mention(models.Model):
        post = models.ForeignKey(BlogPost, on_delete=models.CASCADE, related_name="+")
        writer = models.ForeignKey(Author, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+")

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Mention)
    mentions = Mention.objects.using(pg.ALIAS).order_by("pk")
    orphan = mentions.create(post_id=1, writer_id=42)
    real = mentions.create(post_id=1, writer_id=2)
    mentions.create(post_id=3, writer_id=1)

    def candidates():
        return mentions.filter(writer__name="Bob")

    rows = candidates()
    selected = rows.select_related("post__author")
    # An active join still filters out missing targets when a live condition
    # is replaced by a local one. Retain the original aliases and refcounts.
    replacement = mentions.filter(pk__gte=orphan.pk).query.where.children
    reference = candidates()
    reference.query.where.children[:] = replacement
    expected = [row.pk for row in reference]
    assert orphan.pk not in expected
    api = BoltAPI()

    @api.get("/read")
    async def read():
        row = await rows.aget()
        assert row.pk == real.pk
        assert not row._state.fields_cache
        joined = await selected.aget()
        assert "writer" not in joined._state.fields_cache
        assert joined.post.author.name == "Ada"
        assert joined.writer_id == real.writer_id
        rows.query.where.children[:] = replacement
        assert (await rows.afirst()).pk == expected[0]
        assert (await rows.alast()).pk == expected[-1]
        assert await rows.acount() == len(expected)
        assert await rows.aaggregate(total=models.Count("pk")) == {"total": len(expected)}
        with pytest.raises(Mention.DoesNotExist):
            await rows.aget(pk=orphan.pk)
        return {"ok": True}

    check(api)


def test_terminal_can_reuse_a_trimmed_join_with_a_live_on_clause(on_loop):
    def rows():
        posts = BlogPost.objects.using(pg.ALIAS).filter(author_id=1).order_by("pk")
        table = Author._meta.db_table
        assert posts.query.alias_refcount[table] == 0
        posts.query.alias_map[table].join_fields = ((BlogPost._meta.pk, Author._meta.pk),)
        return posts

    expected = rows().get(author__name="Bob").pk
    latest = rows().latest("author__name", "-pk").pk
    assert expected == latest == 2
    posts = rows()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await posts.aexists()
        assert (await posts.aget(author__name="Bob")).pk == expected
        assert (await posts.alatest("author__name", "-pk")).pk == latest
        return {"ok": True}

    check(api)


def test_public_slice_keeps_a_trimmed_alias_available_for_later_reads(on_loop):
    def source():
        return BlogPost.objects.using(pg.ALIAS).filter(author_id=1).order_by("pk")

    by_author = source()
    alias = Author._meta.db_table
    query = by_author.query
    join = query.alias_map[alias]
    expected = list(source().values_list("pk", flat=True))
    assert len(expected) > 1 and query.alias_refcount[alias] == 0
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert [row.pk async for row in by_author.all()[1:]] == expected[1:]
        assert [row.pk async for row in by_author] == expected
        assert by_author.query is query and query.alias_map[alias] is join
        assert query.alias_refcount[alias] == 0
        related = by_author.select_related("author")
        assert [row.author.name async for row in related] == ["Ada"] * len(expected)
        assert all("author" not in row._state.fields_cache for row in by_author._result_cache)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("to_field", [None, "code"])
@isolate_apps("tests")
def test_related_meta_ordering_keeps_the_joined_key(on_loop, to_field):
    key = to_field or "pk"

    class Person(models.Model):
        code = models.IntegerField(unique=True, db_column="person code")

        class Meta:
            app_label = "tests"
            ordering = [key]

    class Article(models.Model):
        author = models.ForeignKey(
            Person, to_field=to_field, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+"
        )
        editor = models.ForeignKey(
            Person, to_field=to_field, null=True, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+"
        )

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Person)
        editor.create_model(Article)
    for pk in (2, 3):
        Person.objects.using(pg.ALIAS).create(pk=pk, code=pk)
    articles = Article.objects.using(pg.ALIAS)
    for pk, target in enumerate((1, 2, 3, 9), 1):
        articles.create(pk=pk, author_id=target, editor_id=target)

    # Django expands Person.Meta.ordering relative to the joined table.
    # Naming the target field traverses from the base and trims the join.
    rows = articles.filter(pk__gt=0)
    by_author = rows.order_by("author", "pk")
    by_editor = rows.order_by("editor", "pk")
    by_key = rows.order_by(f"author__{key}", "pk")
    projected = by_editor.values_list(f"editor__{key}", flat=True).distinct()
    assert [row.pk for row in by_author.all()] == [2, 3]
    assert [row.pk for row in by_editor.all()] == [2, 3, 1, 4]
    assert [row.pk for row in by_key.all()] == [1, 2, 3, 4]
    assert list(projected.all()) == [2, 3, 1, 9]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await by_author.afirst()).pk == 2
        assert (await by_author.alast()).pk == 3
        assert (await by_editor.afirst()).pk == 2
        assert (await by_key.afirst()).pk == 1
        assert (await by_key.alast()).pk == 4
        assert (await rows.aearliest("editor", "pk")).pk == 2
        assert (await rows.alatest("author", "pk")).pk == 3
        assert (await rows.aearliest(f"editor__{key}", "pk")).pk == 1
        assert [value async for value in projected] == [2, 3, 1, 9]
        # A matching projection alias takes precedence over Meta.ordering.
        assert [value async for value in by_editor.values_list("editor", flat=True)] == [1, 2, 3, 9]
        return {"ok": True}

    check(api)
