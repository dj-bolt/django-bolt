"""SQL shape reuse across Django joins on a PostgreSQL worker."""

from __future__ import annotations

import pytest
from django.core.exceptions import FieldError
from django.db import connections
from django.db.models import FilteredRelation, Q

from django_bolt import BoltAPI, _orm_compiler
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Comment, User, UserProfile

from . import test_async_orm_on_loop_postgres as pg

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


@pytest.fixture
def compiles(monkeypatch):
    compiled = []
    original = _orm_compiler.SQLCompiler.get_select

    def track(compiler, *args, **kwargs):
        compiled.append(compiler.query.model)
        return original(compiler, *args, **kwargs)

    monkeypatch.setattr(_orm_compiler.SQLCompiler, "get_select", track)
    return compiled


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_joined_reads_use_live_predicates_and_relation_caches(on_loop, loop_selects, compiles):
    api = BoltAPI()

    @api.get("/joins")
    async def joins():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("author__name", "title")
        for author, names in (("Ada", ["Lanes", "Loops"]), ("Bob", ["Pools"]), ("' OR TRUE --", [])):
            filtered = posts.filter(author__name=author)
            assert [p.title async for p in filtered.select_related("author") if p.author.name == author] == names
            assert await filtered.acount() == len(names)
            assert await filtered.aexists() is bool(names)
        assert len(compiles) == 3

        # The SELECT may introduce a join that wasn't present in the WHERE.
        for title, expected in (("Loops", "Ada"), ("Pools", "Bob")):
            post = await posts.select_related("author").aget(title=title)
            assert post.author.name == expected
        assert len(compiles) == 4
        with pytest.raises(FieldError):
            await posts.select_related("author_id").aget(title="Loops")
        compiles.clear()

        for tag, expected in (("rust", ["Lanes", "Loops", "Pools"]), ("django", ["Loops", "Pools"])):
            filtered = posts.filter(tags__name=tag)
            assert [title async for title in filtered.values_list("title", flat=True)] == expected
        assert len(compiles) == 1

        for name, expected in (("Loops", "Ada"), ("Pools", "Bob")):
            rows = posts.filter(title=name).values_list("author__name", flat=True)
            assert [row async for row in rows] == [expected]
        assert len(compiles) == 2
        assert len(loop_selects) == 15
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/joins").json() == {"ok": True}


def test_same_target_different_join_paths_and_filtered_relations(on_loop, loop_selects, compiles):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    Comment.objects.using(pg.ALIAS).create(
        author=Author.objects.using(pg.ALIAS).get(name="Bob"),
        post=BlogPost.objects.using(pg.ALIAS).get(title="Loops"),
        text="hello",
    )
    compiles.clear()
    api = BoltAPI()

    @api.get("/aliases")
    async def aliases():
        comments = Comment.objects.using(pg.ALIAS)
        for _ in range(2):
            comment = await comments.select_related("post__author", "author").aget(text="hello")
            assert (comment.author.name, comment.post.author.name) == ("Bob", "Ada")
            assert await comments.filter(author__name="Bob").aexists()
            assert not await comments.filter(post__author__name="Bob").aexists()
        assert len(compiles) == 3
        for name in ("Ada", "Bob"):
            qs = comments.alias(writer=FilteredRelation("author", condition=Q(author__name=name)))
            assert (await qs.filter(writer__isnull=False).aexists()) is (name == "Bob")
        assert len(compiles) == 5
        assert len(loop_selects) == 8
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/aliases").json() == {"ok": True}


def test_reverse_outer_join_retains_missing_relations(on_loop, loop_selects, compiles):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(User)
        editor.create_model(UserProfile)
    user = User.objects.using(pg.ALIAS).create(username="ada", email="ada@example.org")
    User.objects.using(pg.ALIAS).create(username="bob", email="bob@example.org")
    UserProfile.objects.using(pg.ALIAS).create(user=user, bio="hello")
    compiles.clear()
    api = BoltAPI()

    @api.get("/profiles")
    async def profiles():
        qs = User.objects.using(pg.ALIAS).select_related("profile")
        ada = await qs.aget(username="ada")
        assert ada.profile.user is ada
        bob = await qs.aget(username="bob")
        with pytest.raises(UserProfile.DoesNotExist):
            _ = bob.profile
        assert len(compiles) == 1
        assert len(loop_selects) == 2
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/profiles").json() == {"ok": True}
