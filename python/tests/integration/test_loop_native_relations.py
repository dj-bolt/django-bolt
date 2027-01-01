"""Compile relationship paths on a PostgreSQL loop without building a Django Query."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from copy import deepcopy

import django
import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.db import connections, models
from django.db.models import Count, F, Q
from django.db.models.functions import Lower
from django.db.models.lookups import Exact
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost, Comment, Tag, User, UserProfile

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


class Byline(models.Model):
    code = models.TextField()
    writer = models.ForeignKey(Author, null=True, on_delete=models.CASCADE, related_name="+")
    parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "native_relations"
        db_table = "native byline"


@pytest.fixture
def bylines(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Byline)
    authors = Author.objects.using(pg.ALIAS)
    bylines = Byline.objects.using(pg.ALIAS)
    a = bylines.create(code="A", writer=authors.get(name="Ada"))
    b = bylines.create(code="B", writer=authors.get(name="Bob"), parent=a)
    c = bylines.create(code="C", parent=b)
    bylines.create(code="D", parent=c)


def test_forward_projections_and_terminal_lookups(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = BlogPost.objects.using(pg.ALIAS).order_by("author__name", "title")
            ada = posts.filter(Q(author__name__istartswith="a") & ~Q(author__email="unknown"))
            assert await ada.acount() == 2
            assert await ada[1:].acount() == 1
            assert await ada.aexists()
            assert await ada.aaggregate(total=Count("pk")) == {"total": 2}
            assert [row async for row in ada.values("author__name", "title")] == [
                {"author__name": "Ada", "title": "Lanes"},
                {"author__name": "Ada", "title": "Loops"},
            ]
            rows = posts.exclude(author__name__in=["Ada"]).values_list("title", "author__name", named=True)
            assert (await rows.aget()).author__name == "Bob"
            assert (await posts.aget(author__name="Bob")).title == "Pools"
            assert (await posts.alatest("author__name")).title == "Pools"
            assert (await posts.values_list("author__name", flat=True).alast()) == "Bob"
            assert [name async for name in posts.values_list("author__name", flat=True).aiterator(chunk_size=1)] == [
                "Ada",
                "Ada",
                "Bob",
            ]
        assert not calls, calls
        assert len(loop_selects) == 13  # Nine SELECTs and four FETCHes, including end of cursor.
        return {"ok": True}

    check(api)


def test_joins_omit_unused_tables_and_match_django_sql(bylines):
    def queries():
        posts = BlogPost.objects.using(pg.ALIAS)
        rows = Byline.objects.using(pg.ALIAS)
        return [
            posts.filter(author__name="Ada").order_by("author__name").values("title", "author__name"),
            posts.filter(author__pk__in=[1, 2]).order_by("author__id").values_list("author__id", flat=True),
            posts.filter(tags__name__icontains="us%").order_by("tags__name"),
            posts.filter(tags__pk__in=[1, 2]).values("tags__pk", "title"),
            rows.filter(writer__name="Ada"),
            rows.filter(writer__name__isnull=True),
            rows.filter(Q(writer__email="mail") | Q(code="B")),
            rows.exclude(writer__name__in=["Bob", None]),
            rows.filter(parent__writer__name="Ada").values_list("parent__writer__email", flat=True),
            rows.order_by("parent__writer__name", "code")[:3],
            Author.objects.using(pg.ALIAS).filter(posts__title="Loops").values("posts__title"),
            Author.objects.using(pg.ALIAS).order_by("posts__title").values("posts__title", "name"),
        ]

    expected = [q.query.get_compiler(using=pg.ALIAS).as_sql() for q in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for query, reference in zip(queries(), expected, strict=True):
                compiled = _orm_native.compile_select(query, connections[pg.ALIAS], "all")
                assert compiled is not None, reference
                sql, params, _ = compiled
                assert (sql, params) == reference
                assert tuple(map(type, params)) == tuple(map(type, reference[1]))
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_nullable_paths_promote_joins_and_preserve_negative_filters(bylines):
    api = BoltAPI()

    def sources():
        qs = Byline.objects.using(pg.ALIAS).order_by("code")
        return [
            qs.filter(writer__name="Ada"),
            qs.filter(writer__pk__isnull=True),
            qs.filter(parent__writer__name__isnull=True),
            qs.filter(Q(writer__name="Bob") | Q(parent__writer__email="bob@example.com")),
            qs.filter(Q(writer__email="mail") | Q(code="D")),
            qs.filter(Q(writer_id__gt=0) | Q(parent__writer_id__in=[1, None])),
            qs.filter(writer_id__isnull=True, parent__writer__name="Bob"),
            qs.exclude(writer__name="Ada"),
            qs.exclude(Q(writer__name="Bob") | Q(parent__writer__name="Bob")),
            qs.exclude(parent__writer__name__in=[None, "Bob"]),
            qs.filter(parent__writer__name="Ada").exclude(writer__name="Ada"),
            qs.filter(Q(parent__writer__name="Ada") | Q(parent__writer__name="Bob")),
        ]

    expected = [list(source.values_list("code", "parent__writer__name")) for source in sources()]

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for source, wanted in zip(sources(), expected, strict=True):
                assert [row async for row in source.values_list("code", "parent__writer__name")] == wanted
                assert await source.acount() == len(wanted)
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_multi_valued_paths_keep_each_filter_scope(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
            rust = posts.filter(tags__name="rust")
            assert [r async for r in rust.values_list("title", flat=True)] == ["Lanes", "Loops", "Pools"]
            assert await posts.filter(tags__name="rust", tags__description="").acount() == 3
            assert await Tag.objects.using(pg.ALIAS).filter(posts__author__name="Ada").acount() == 3
            authors = Author.objects.using(pg.ALIAS).order_by("name", "posts__title")
            projected = authors.values_list("name", "posts__title")
            assert await projected.acount() == 4
            assert [r async for r in projected] == [("Ada", "Lanes"), ("Ada", "Loops"), ("Bob", "Pools"), ("Cy", None)]
            assert [r.title async for r in posts.filter(Q(tags__name="django") | Q(title="Lanes"))] == [
                "Lanes",
                "Loops",
                "Pools",
            ]
        assert not calls, calls
        # Django allocates separate aliases for a later filter and NOT EXISTS for an exclusion.
        assert await rust.filter(tags__name="django").acount() == 2
        assert await rust.exclude(tags__name="django").acount() == 1
        assert await posts.values("tags__name").filter(tags__name="django").acount() == 4
        assert await posts.values("tags__name").values("title").acount() == 5
        return {"ok": True}

    check(api)


def test_negated_filter_reuses_only_the_current_filters_materialized_aliases(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    posts = BlogPost.objects.using(pg.ALIAS)
    authors = Author.objects.using(pg.ALIAS)
    comments = Comment.objects.using(pg.ALIAS)
    comments.create(author=authors.get(name="Ada"), post=posts.get(title="Pools"), text="lead")
    comments.create(author=authors.get(name="Bob"), post=posts.get(title="Loops"), text="reply")

    def queries():
        rows = BlogPost.objects.using(pg.ALIAS)
        lead = Q(author__comments__text="lead")
        reply = Q(comments__text="reply")
        hidden = Q(comments__text="hidden")
        # The first materialized comment join belongs to the author. Neither
        # a correlated subquery nor a deferred ordering reserves that alias.
        return (
            rows.filter(~hidden, lead, ~reply),
            rows.order_by("comments__text").filter(lead, ~reply),
            rows.filter(~hidden).filter(lead, ~reply),
            rows.filter(lead).filter(~reply),  # A separate filter starts a new scope.
        )

    expected = [sorted(q.values_list("title", flat=True)) for q in queries()]
    assert expected == [["Lanes", "Loops"]] * 3 + [["Lanes"]]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for query, titles in zip(queries(), expected, strict=True):
                assert await query.acount() == len(titles)
                assert sorted([title async for title in query.values_list("title", flat=True)]) == titles
        assert not calls, calls
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_exclusions_keep_aliases_reserved_by_trimmed_foreign_keys(on_loop):
    class Reviewer(models.Model):
        score = models.IntegerField()
        parent = models.ForeignKey("self", null=True, related_name="children", on_delete=models.CASCADE)
        favorite = models.ForeignKey("Review", null=True, related_name="+", on_delete=models.SET_NULL)

        class Meta:
            app_label = "tests"

    class Review(models.Model):
        score = models.IntegerField()
        reviewer = models.ForeignKey(Reviewer, on_delete=models.CASCADE, related_name="reviews")

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Reviewer)
        editor.create_model(Review)
    people = Reviewer.objects.using(pg.ALIAS)
    reviews = Review.objects.using(pg.ALIAS)
    root = people.create(score=-1)
    for score, ratings in ((10, (1, 2)), (20, (1,))):
        person = people.create(score=score, parent=root)
        for rating in ratings:
            people.create(score=rating, parent=person)
            review = reviews.create(score=rating, reviewer=person)
        people.filter(pk=person.pk).update(favorite=review)

    def queries():
        rows = Reviewer.objects.using(pg.ALIAS)
        children = Q(children__score=1) & ~Q(children__score=2)
        ratings = Q(reviews__score=1) & ~Q(reviews__score=2)
        parent = Q(parent__score=-1)
        check_child = parent & ~Q(children__score=2)
        # Django keeps the alias even when it can use the local FK column.
        # The positive join now has a different alias from the inner query.
        return (
            rows.values("parent__pk").filter(children),
            rows.exclude(parent__children__score=99).filter(children),
            rows.filter(favorite_id__gt=0).filter(children),
            rows.filter(favorite_id__gt=0).filter(ratings),
            rows.values("favorite_id").values("score").filter(ratings),
            # Reversing the projection and first filter changes which
            # relation gets the alias used by the inner self join.
            rows.values("favorite__pk").filter(parent).filter(check_child),
            rows.filter(parent).values("favorite__pk").filter(check_child),
        )

    expected = [sorted(q.values_list("score", flat=True)) for q in queries()]
    assert expected == [[20]] * 6 + [[10, 20]]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for query, scores in zip(queries(), expected, strict=True):
                assert await query.acount() == len(scores)
                assert sorted([score async for score in query.values_list("score", flat=True)]) == scores
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_permission_ordering_and_many_to_many(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (ContentType, Permission, Group):
            editor.create_model(model)
    groups = Group.objects.using(pg.ALIAS)
    group = groups.create(name="editors")
    for name in ("read", "change"):
        kind = ContentType.objects.using(pg.ALIAS).create(app_label="posts", model=name)
        permission = Permission.objects.using(pg.ALIAS).create(content_type=kind, codename=name)
        group.permissions.add(permission)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = Group.objects.using(pg.ALIAS)
            rows = groups.filter(pk=group.pk, permissions__codename="change")
            assert (await rows.aget()).name == "editors"
            assert await groups.filter(permissions__content_type__app_label="posts").acount() == 2
            permissions = Permission.objects.using(pg.ALIAS).filter(group__name="editors")
            assert [p.codename async for p in permissions] == ["change", "read"]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_ordering_follows_the_newest_many_to_many_join(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (ContentType, Permission, Group):
            editor.create_model(model)
    kind = ContentType.objects.using(pg.ALIAS).create(app_label="posts", model="post")
    groups = Group.objects.using(pg.ALIAS)
    # The first pair of groups sorts "read" first. The second pair sorts "change" first.
    for code, first, second in (("read", "a", "z"), ("change", "b", "y")):
        permission = Permission.objects.using(pg.ALIAS).create(content_type=kind, codename=code)
        for name in (first, second):
            groups.create(name=name).permissions.add(permission)

    second = Q(group__name__in=["y", "z"])
    third = Q(group__name__in=["w", "x", "y", "z"])
    reads = [
        lambda rows: rows.order_by("group__name").filter(second),
        lambda rows: rows.order_by("-group__name").filter(second),
        lambda rows: rows.order_by(F("group__name")).filter(second),
        lambda rows: rows.order_by(Lower("group__name")).filter(second),
        lambda rows: rows.order_by("group__name").distinct("group__name").filter(second),
        lambda rows: rows.order_by("group__name").filter(second).values_list("codename"),
        lambda rows: rows.order_by("group__name").filter(group__name=F("group__name")).filter(second),
        # A selected column keeps its join.
        lambda rows: rows.values_list("codename", "group__name").order_by("-group__name").filter(second),
        lambda rows: rows.order_by("group__name").values_list("codename", "group__name").filter(second),
        lambda rows: rows.values_list("group__name").order_by("group__name").filter(second).values_list("codename"),
        # A sort by the name of a selected column does not split a group.
        lambda rows: (
            rows.values_list("content_type_id", "group__name")
            .annotate(n=Count("id"))
            .filter(third)
            .order_by("-group__name")
        ),
    ]

    def rows():
        return Permission.objects.using(pg.ALIAS).filter(group__name__in=["a", "b"])

    for code, name in (("read", "w"), ("change", "x")):
        groups.create(name=name).permissions.add(Permission.objects.using(pg.ALIAS).get(codename=code))
    expected = [[getattr(row, "codename", row) for row in read(rows())] for read in reads]
    assert [n for *_, n in expected[-1]] == [2, 2]
    assert expected[:2] == [["change", "read"], ["read", "change"]]
    api = BoltAPI()

    @api.get("/read")
    async def read_all():
        native = [type(read(rows())._query) is _orm_native._Pending for read in reads]
        assert [i for i, found in enumerate(native) if not found] == [3]
        assert [[getattr(row, "codename", row) async for row in read(rows())] for read in reads] == expected
        return {"ok": True}

    check(api)


def test_a_required_key_without_a_constraint_keeps_an_outer_join(on_loop):
    with isolate_apps():

        class Region(models.Model):
            name = models.TextField()

            class Meta:
                app_label = "native_relations"

        class Shop(models.Model):
            name = models.TextField()
            region = models.ForeignKey(Region, models.DO_NOTHING, db_constraint=False)
            owner = models.ForeignKey(Region, models.DO_NOTHING, null=True, db_constraint=False, related_name="+")
            number = models.IntegerField(default=7)

            class Meta:
                app_label = "native_relations"

        class Sale(models.Model):
            shop = models.ForeignKey(Shop, models.CASCADE, null=True)

            class Meta:
                app_label = "native_relations"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Region, Shop, Sale):
            editor.create_model(model)
    # The region of this shop does not exist.
    shop = Shop.objects.using(pg.ALIAS).create(name="a", region_id=404, owner_id=7)
    sale = Sale.objects.using(pg.ALIAS).create(shop=shop)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = Sale.objects.using(pg.ALIAS).filter(Q(shop__name="a") | Q(shop__region__name="b"))
        assert [row.pk async for row in rows] == [sale.pk]
        assert await rows.acount() == 1
        assert await Sale.objects.using(pg.ALIAS).filter(shop__name="a").acount() == 1
        # A comparison with a column also makes the join of the same key an inner join.
        shops = Shop.objects.using(pg.ALIAS).filter(owner__id=F("number"))
        assert [row.name async for row in shops] == ["a"]
        assert [row.name async for row in shops.select_related("owner")] == []
        return {"ok": True}

    check(api)


def test_late_lookup_registration_and_branch_replay(on_loop):
    class Rewrite(Exact):
        def get_prep_lookup(self):
            self.rhs = "Bob"
            return super().get_prep_lookup()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        titles = BlogPost.objects.using(pg.ALIAS).order_by("title").values_list("title", flat=True)
        names = ["Ada"]
        condition = Q(author__name__in=names)
        with django_calls() as calls:
            ada = titles.filter(author__name="Ada")
            selected = titles.filter(condition)
        assert not calls, calls
        names.clear()
        condition.children.clear()
        copied = deepcopy(selected)
        assert copied.query.sql_with_params()[1] == ("Ada",)
        assert [title async for title in copied] == ["Lanes", "Loops"]
        with register_lookup(Author._meta.get_field("name"), Rewrite):
            assert [title async for title in ada] == ["Lanes", "Loops"]
            assert [title async for title in titles.filter(author__name="Ada")] == ["Pools"]
        with django_calls() as calls:
            assert [title async for title in selected] == ["Lanes", "Loops"]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_explicit_default_nested_and_cleared_select_related(on_loop, loop_selects):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    Comment.objects.using(pg.ALIAS).create(
        post=BlogPost.objects.using(pg.ALIAS).get(title="Loops"),
        author=Author.objects.using(pg.ALIAS).get(name="Bob"),
        text="ok",
    )
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            comments = Comment.objects.using(pg.ALIAS)
            nested = comments.select_related("post__author").select_related("author")
            row = await nested.aget(text="ok")
            assert (row.author.name, row.post.author.name) == ("Bob", "Ada")
            with (
                pytest.warns(PendingDeprecationWarning, match="select_related")
                if django.VERSION >= (6, 1)
                else nullcontext()
            ):
                rows = comments.select_related()
            assert [(r.author.name, r.post.author.name) async for r in rows] == [("Bob", "Ada")]
            assert (await nested.select_related(None).aget())._state.fields_cache == {}
            assert await nested.acount() == 1
            assert await nested.values_list("post__author__name", flat=True).aget() == "Ada"
            assert [r.post.author.name async for r in nested.aiterator(chunk_size=1)] == ["Ada"]
        assert not calls, calls
        assert len(loop_selects) == 7  # Five SELECTs and two FETCHes.
        assert nested.query.select_related == {"post": {"author": {}}, "author": {}}
        with pytest.raises(FieldError):
            await comments.select_related("author_id").aget()
        with pytest.raises(TypeError, match="Cannot call select_related"):
            comments.values("pk").select_related("post")
        return {"ok": True}

    check(api)


def test_missing_nested_and_reverse_one_to_one_cache(bylines):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(User)
        editor.create_model(UserProfile)
    users = User.objects.using(pg.ALIAS)
    ada = users.create(username="Ada", email="ada@example.com")
    users.create(username="Bob", email="bob@example.com")
    UserProfile.objects.using(pg.ALIAS).create(user=ada, bio="Hello")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = Byline.objects.using(pg.ALIAS).select_related("writer", "parent__writer").order_by("code")
            assert [
                (r.code, r.writer and r.writer.name, r.parent and r.parent.writer and r.parent.writer.name)
                async for r in rows
            ] == [("A", "Ada", None), ("B", "Bob", "Ada"), ("C", None, "Bob"), ("D", None, None)]
            profiles = User.objects.using(pg.ALIAS).select_related("profile")
            user = await profiles.aget(username="Ada")
            assert user.profile.user is user
            with pytest.raises(UserProfile.DoesNotExist):
                _ = (await profiles.aget(username="Bob")).profile
        assert not calls, calls
        return {"ok": True}

    check(api)


class Writer(models.Model):
    name = models.TextField()

    class Meta:
        app_label = "django_bolt"


class Profile(models.Model):
    writer = models.OneToOneField(Writer, on_delete=models.CASCADE, primary_key=True, related_name="info")
    text = models.TextField()

    class Meta:
        app_label = "django_bolt"


class Details(models.Model):
    profile = models.OneToOneField(Profile, on_delete=models.CASCADE, related_name="details")
    number = models.IntegerField()

    class Meta:
        app_label = "django_bolt"


def test_related_one_to_one_primary_key(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Writer)
        editor.create_model(Profile)
        editor.create_model(Details)
    author = Writer.objects.using(pg.ALIAS).create(name="Ada")
    profile = Profile.objects.using(pg.ALIAS).create(writer=author, text="hello")
    Details.objects.using(pg.ALIAS).create(profile=profile, number=73)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            row = await Writer.objects.using(pg.ALIAS).select_related("info__details").aget(name="Ada")
            assert row.info.writer is row
            assert row.info.details.profile is row.info
            assert row.info.details.number == 73
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_cached_join_reads_shared_and_related_field_hooks_on_every_get(bylines, monkeypatch):
    api = BoltAPI()

    def upper(self, compiler, sql, params):
        return f"UPPER({sql})", params

    @api.get("/read")
    async def read():
        posts = BlogPost.objects.using(pg.ALIAS).select_related("author")

        async def row():
            post = await posts.aget(title="Loops")
            return post.title, post.author.name, post.author.email

        original = ("Loops", "Ada", "ada@example.com")
        assert await row() == original
        # Both paths reach Author, but only BlogPost already checks CharField.
        credits = Byline.objects.using(pg.ALIAS).select_related("writer")
        assert (await credits.aget(code="A")).writer.name == "Ada"
        with monkeypatch.context() as patch:
            patch.setattr(models.CharField, "select_format", upper)
            assert await row() == ("LOOPS", "ADA", "ADA@EXAMPLE.COM")
            assert (await credits.aget(code="A")).writer.name == "ADA"
        with monkeypatch.context() as patch:
            patch.setattr(models.EmailField, "select_format", upper)
            assert await row() == ("Loops", "Ada", "ADA@EXAMPLE.COM")
        with monkeypatch.context() as patch:
            name = Author._meta.get_field("name")
            patch.setattr(name, "select_format", upper.__get__(name))
            assert await row() == ("Loops", "ADA", "ada@example.com")
        assert await row() == original
        return {"ok": True}

    check(api)


def test_live_backend_join_hooks_change_fresh_and_prebuilt_reads(on_loop, monkeypatch):
    prebuilt = BlogPost.objects.using(pg.ALIAS).select_related("author").order_by("title")
    restricted = prebuilt.filter(author__name__in=["Ada", "Bob"])
    api = BoltAPI()

    def no_match(self, lhs_table, lhs_field, rhs_table, rhs_field):
        return lhs_field.get_col(lhs_table), models.Value(None, output_field=models.IntegerField())

    @api.get("/read")
    async def read():
        ops = connections[pg.ALIAS].ops
        posts = BlogPost.objects.using(pg.ALIAS)
        related = posts.select_related("author")
        filtered = posts.filter(author__name="Ada")
        nested = posts.filter(pk__in=filtered.values("pk"))

        async def results():
            return (
                await prebuilt.afirst() is not None,
                await related.afirst() is not None,
                await filtered.acount(),
                await nested.aexists(),
            )

        assert await results() == (True, True, 2, True)
        assert (await restricted.aget(title="Loops")).author.name == "Ada"
        for target in (ops, type(ops), type(ops).__base__):
            with monkeypatch.context() as patch:
                patch.setattr(target, "prepare_join_on_clause", no_match.__get__(ops) if target is ops else no_match)
                assert await results() == (False, False, 0, False)
                with pytest.raises(BlogPost.DoesNotExist):
                    await restricted.aget(title="Loops")
            assert await results() == (True, True, 2, True)
            assert (await restricted.aget(title="Loops")).author.name == "Ada"
        return {"ok": True}

    check(api)


def test_join_type_hooks_stay_on_the_worker(on_loop, monkeypatch):
    posts = BlogPost.objects.using(pg.ALIAS).select_related("author")
    api = BoltAPI()
    calls = []

    def observe(method):
        def track(field, connection):
            calls.append(threading.get_ident())
            return method(field, connection)

        return track

    @api.get("/read")
    async def read():
        assert (await posts.aget(title="Loops")).author.name == "Ada"
        for cls, name in (
            (models.ForeignKey, "db_type"),
            (type(Author._meta.pk), "rel_db_type"),
            (models.Field, "db_type_parameters"),
        ):
            calls.clear()
            with monkeypatch.context() as patch:
                patch.setattr(cls, name, observe(getattr(cls, name)))
                assert (await posts.aget(title="Loops")).author.name == "Ada"
            assert calls and threading.get_ident() not in calls
        return {"ok": True}

    check(api)


def test_prebuilt_related_reads_preserve_the_source_and_recheck_sql_hooks(on_loop, monkeypatch):
    posts = BlogPost.objects.using(pg.ALIAS).select_related("author").order_by("title")
    published = posts.filter(published=True)
    page = posts[1:3]
    query = posts.query
    original = query.select_related
    field = BlogPost._meta.get_field("author")
    name = Author._meta.get_field("name")
    api = BoltAPI()

    def only_bob(alias, related_alias):
        return Exact(name.get_col(alias), "Bob")

    @api.get("/read")
    async def read():
        assert (await posts.afirst()).author.name == "Ada"
        assert (await posts.alast()).author.name == "Bob"
        assert (await page.afirst()).title == "Loops"
        assert (await published.aearliest("title")).title == "Loops"
        assert (await published.alatest("title")).author.name == "Bob"
        assert (await published.aget(author__name="Ada")).title == "Loops"
        assert await page.acount() == 2
        assert await page.aexists()
        assert await published.aaggregate(n=Count("pk")) == {"n": 2}
        with monkeypatch.context() as patch:
            patch.setattr(field, "get_extra_restriction", only_bob)
            assert (await posts.afirst()).title == "Pools"
            assert await posts.acount() == 3
        assert (await posts.afirst()).title == "Lanes"
        assert posts.query is query and query.select_related is original
        assert posts._result_cache is page._result_cache is published._result_cache is None
        return {"ok": True}

    check(api)


def test_prebuilt_join_reads_current_nested_selection(bylines):
    rows = Byline.objects.using(pg.ALIAS).select_related("parent__writer", "writer")
    selected = rows.query.select_related
    names = Author.objects.using(pg.ALIAS).order_by("-name")[1:3]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await names.afirst()).name == "Bob"
        assert await names.acount() == 2 and await names.aexists()
        assert (await rows.aget(code="A")).parent is None
        b = await rows.aget(code="B")
        assert b.writer.name == "Bob" and b.parent.writer.name == "Ada"
        selected["parent"].clear()
        b = await rows.aget(code="B")
        assert b.writer.name == "Bob" and "writer" not in b.parent._state.fields_cache
        selected["parent"]["writer"] = {}
        assert (await rows.aget(code="B")).parent.writer.name == "Ada"
        selected["bad_relation"] = {}
        with pytest.raises(FieldError):
            await rows.aget(code="B")
        assert rows.query.select_related is selected
        assert names._result_cache is rows._result_cache is None
        return {"ok": True}

    check(api)


def test_live_join_restriction_is_respected(on_loop, monkeypatch):
    field = BlogPost._meta.get_field("author")
    name = Author._meta.get_field("name")
    api = BoltAPI()

    def only_bob(alias, related_alias):
        return Exact(name.get_col(alias), "Bob")

    @api.get("/read")
    async def read():
        rows = BlogPost.objects.using(pg.ALIAS).filter(author__name__in=["Ada", "Bob"]).select_related("author")
        assert _orm_native.compile_select(rows, connections[pg.ALIAS], "all") is not None
        with monkeypatch.context() as patch:
            patch.setattr(field, "get_extra_restriction", only_bob)
            assert _orm_native.compile_select(rows, connections[pg.ALIAS], "all") is None
            assert [(row.title, row.author.name) async for row in rows] == [("Pools", "Bob")]
        return {"ok": True}

    check(api)


def test_bare_relations_preserve_ordering_and_alias_priority(on_loop):
    def sources():
        posts = BlogPost.objects.using(pg.ALIAS)
        authors = Author.objects.using(pg.ALIAS)
        tags = Tag.objects.using(pg.ALIAS)
        return [
            posts.filter(tags__isnull=False).order_by("author", "tags").values("title", "tags"),
            posts.filter(tags__in=[1, 2]).order_by("tags", "pk").values("pk", "tags__name"),
            posts.filter(tags=1).order_by("-author").values_list("title", "author__name"),
            authors.filter(posts__isnull=True).order_by("name").values("name", "posts"),
            authors.filter(posts__isnull=False).order_by("posts").values("pk", "posts__title"),
            authors.filter(posts__in=[1, 2]).order_by("-posts").values("name"),
            authors.filter(posts=1).order_by("posts").values("posts", "name"),
            tags.order_by("-posts", "pk").values("name", "posts__title"),
            tags.order_by("-posts").values("name", "posts"),
            Comment.objects.using(pg.ALIAS).order_by("post", "post__author").values("text"),
            Group.objects.using(pg.ALIAS).order_by("-permissions").values("name"),
        ]

    expected = [source.query.get_compiler(using=pg.ALIAS).as_sql() for source in sources()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for qs, reference in zip(sources(), expected, strict=True):
                compiled = _orm_native.compile_select(qs, connections[pg.ALIAS], "all")
                assert compiled is not None, reference
                sql, params, _ = compiled
                assert (sql, params) == reference
                assert tuple(map(type, params)) == tuple(map(type, reference[1]))
            posts = BlogPost.objects.using(pg.ALIAS)
            rust = await Tag.objects.using(pg.ALIAS).aget(name="rust")
            assert await posts.filter(tags=rust.pk).acount() == 3
            assert await posts.filter(tags__isnull=True).acount() == 0
            authors = Author.objects.using(pg.ALIAS)
            assert (await authors.aget(posts__isnull=True)).name == "Cy"
            assert [name async for name in authors.order_by("posts").values_list("name", flat=True)] == [
                "Cy",
                "Bob",
                "Ada",
                "Ada",
            ]
        assert not calls, calls
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_explicit_through_fields_and_alternate_foreign_key(on_loop):
    class Reviewer(models.Model):
        handle = models.TextField(unique=True)
        name = models.TextField()

        class Meta:
            app_label = "tests"

    class Paper(models.Model):
        title = models.TextField()
        reviewers = models.ManyToManyField(
            Reviewer, through="Assignment", through_fields=("paper", "reader"), related_name="papers"
        )

        class Meta:
            app_label = "tests"

    class Assignment(models.Model):
        editor = models.ForeignKey(Reviewer, on_delete=models.CASCADE, related_name="+")
        reader = models.ForeignKey(Reviewer, to_field="handle", db_column="reader code", on_delete=models.CASCADE)
        paper = models.ForeignKey(Paper, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Reviewer, Paper, Assignment):
            editor.create_model(model)
    ada = Reviewer.objects.using(pg.ALIAS).create(name="Ada", handle="a")
    bob = Reviewer.objects.using(pg.ALIAS).create(name="Bob", handle="b")
    paper = Paper.objects.using(pg.ALIAS).create(title="Loops")
    Assignment.objects.using(pg.ALIAS).create(paper=paper, reader=ada, editor=bob)

    def queries():
        papers = Paper.objects.using(pg.ALIAS)
        reviewers = Reviewer.objects.using(pg.ALIAS)
        return [
            papers.filter(reviewers__name="Ada").values("title", "reviewers"),
            papers.filter(reviewers="a").values("title", "reviewers__handle"),
            papers.filter(reviewers=ada).values("title", "reviewers__handle"),
            papers.order_by("reviewers__handle").values("reviewers__pk"),
            reviewers.filter(papers__title="Loops").values_list("name", flat=True),
            reviewers.filter(papers__isnull=True).values_list("name", flat=True),
        ]

    expected = [list(qs) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for qs, reference in zip(queries(), expected, strict=True):
                assert [row async for row in qs] == reference
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_loaded_relation_instances_are_snapshotted_at_filter_time(on_loop, monkeypatch):
    ada = Author.objects.using(pg.ALIAS).get(name="Ada")
    bob = Author.objects.using(pg.ALIAS).get(name="Bob")
    loops = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    rust = Tag.objects.using(pg.ALIAS).get(name="rust")
    pk = ada.pk
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
            authors = Author.objects.using(pg.ALIAS)
            chosen = [ada]
            single = posts.filter(author=ada)
            group = posts.filter(author__in=chosen)
            combined = posts.filter(Q(author=ada) | Q(title="Pools"))
            assert await posts.exclude(author_id=ada).acount() == 1
            assert await posts.filter(tags=rust).acount() == 3
            assert (await authors.aget(posts=loops)).name == "Ada"
            assert (await posts.aget(author__exact=bob)).title == "Pools"
            ada.pk = bob.pk
            chosen.clear()
            assert [p.title async for p in single] == ["Lanes", "Loops"]
            assert [p.title async for p in group] == ["Lanes", "Loops"]
            assert await combined.acount() == 3
        assert not calls, calls
        assert single.query.sql_with_params()[1] == (pk,)
        assert group.query.sql_with_params()[1] == (pk,)
        with pytest.raises(ValueError, match="must be saved"):
            posts.filter(author=Author())
        with pytest.raises(ValueError, match="Must be"):
            posts.filter(author=rust)
        with monkeypatch.context() as patch:
            patch.setattr(Author, "_is_pk_set", lambda _self: False)
            with pytest.raises(ValueError, match="must be saved"):
                posts.filter(author=ada)
        with monkeypatch.context() as patch:
            patch.setattr(Author, "id", property(lambda _self: pk))
            assert [row.title async for row in posts.filter(author=ada)] == ["Lanes", "Loops"]
        return {"ok": True}

    check(api)


def test_nested_negation_observes_join_type_at_each_lookup(bylines):
    def queries():
        rows = Byline.objects.using(pg.ALIAS).order_by("code")
        # The inner Q temporarily demotes a join. Django determines the
        # later lookup's null guard before the outer Q promotes it again.
        return [
            rows.filter(~(~Q(writer__pk__isnull=False) & Q(writer__name="Ada"))),
            rows.filter(~(~Q(writer__name__isnull=False) & Q(writer__name__in=[None]))),
            rows.filter(~(~Q(parent__writer__pk__isnull=False) & Q(parent__writer__name__in=["Ada", None]))),
        ]

    expected = [list(qs.values_list("code", flat=True)) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for qs, reference in zip(queries(), expected, strict=True):
                assert [code async for code in qs.values_list("code", flat=True)] == reference
                assert await qs.acount() == len(reference)
        assert not calls, calls
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_explicit_and_implicit_paths_share_the_through_alias(on_loop):
    class Person(models.Model):
        name = models.TextField()
        follows = models.ManyToManyField("self", through="Follow", symmetrical=False, related_name="followers")

        class Meta:
            app_label = "tests"

    class Follow(models.Model):
        source = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="outgoing")
        target = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="incoming")
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Person)
        editor.create_model(Follow)
    people = Person.objects.using(pg.ALIAS)
    ada, bob, cy = [people.create(name=name) for name in ("Ada", "Bob", "Cy")]
    follows = Follow.objects.using(pg.ALIAS)
    follows.create(source=ada, target=bob, rank=1)
    follows.create(source=ada, target=cy, rank=2)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        people = Person.objects.using(pg.ALIAS)
        # One filter requires both conditions on the same row. Two filters can match different rows.
        same = people.filter(follows=cy, outgoing__rank=1)
        assert not await same.aexists()
        assert await same.acount() == 0
        assert await people.filter(follows=cy).filter(outgoing__rank=1).aget() == ada
        assert await people.filter(outgoing__rank=1).values_list("follows__name", flat=True).aget() == "Bob"
        source = people.filter(pk=ada.pk)
        pairs = source.values_list("follows__name", "outgoing__rank").order_by("outgoing__rank")
        assert await pairs.acount() == 2
        assert [row async for row in pairs] == [("Bob", 1), ("Cy", 2)]
        counted = source.annotate(first=Count("follows", filter=Q(outgoing__rank=1)))
        assert (await counted.aget()).first == 1
        return {"ok": True}

    check(api)


def test_filtered_aggregate_replay_reuses_prior_joins(on_loop):
    class Rewrite(Exact):
        def get_prep_lookup(self):
            self.rhs = "Pools"
            return super().get_prep_lookup()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS).order_by("name")
            counts = authors.annotate(total=Count("posts")).annotate(
                matches=Count("posts", filter=Q(posts__title="Loops"))
            )
            published = authors.filter(posts__published=True).annotate(
                matches=Count("posts", filter=Q(posts__title="Lanes"))
            )
        assert not calls, calls
        with register_lookup(BlogPost._meta.get_field("title"), Rewrite):
            assert [(a.name, a.total, a.matches) async for a in counts] == [
                ("Ada", 2, 1),
                ("Bob", 1, 0),
                ("Cy", 0, 0),
            ]
            assert [(a.name, a.matches) async for a in published] == [("Ada", 0), ("Bob", 0)]
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_later_join_cannot_shadow_a_positional_aggregate(on_loop):
    class Item(models.Model):
        name = models.TextField()
        count = models.IntegerField()
        parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Item)
    items = Item.objects.using(pg.ALIAS)
    parent = items.create(name="root", count=7)
    child = items.create(name="leaf", count=3, parent=parent)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = Item.objects.using(pg.ALIAS).filter(pk=child.pk)
            annotated = rows.annotate(Count("parent"))
            ordinary = rows.annotate(Count("id")).values_list("parent__name", "id__count")
            assert await ordinary.aget() == ("root", 1)
        assert not calls, calls
        # Django resolves the annotation before the count field on the parent.
        assert await annotated.values_list("parent__name", "parent__count").aget() == ("root", 1)
        filtered = annotated.filter(parent__name="root").filter(parent__count=1)
        assert await filtered.aexists()
        assert await filtered.acount() == 1
        assert await annotated.select_related("parent").values_list("parent__count", flat=True).aget() == 1
        return {"ok": True}

    check(api)
