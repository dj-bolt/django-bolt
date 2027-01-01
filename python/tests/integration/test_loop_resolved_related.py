"""Execute resolved SELECTs and give their column maps to Django's related populators."""

from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.models.query import get_related_populators
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_resolved
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Comment, User, UserProfile

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def resolved_rows(queryset):
    """Use the actual native statement and its metadata independently of the query builder."""
    compiler = queryset.query.get_compiler(using=pg.ALIAS)
    with TestClient(BoltAPI()):
        statement = _orm_resolved.compile_statement(compiler)
    assert statement is not None
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute(*statement)
        rows = cursor.fetchall()
    info = compiler.klass_info
    positions = info["select_fields"]
    names = [compiler.select[i][0].target.attname for i in positions]
    mode = (queryset._fetch_mode,) if hasattr(queryset, "_fetch_mode") else ()
    populators = get_related_populators(info, compiler.select, pg.ALIAS, *mode)
    for row in compiler.results_iter((rows,)):
        obj = queryset.model.from_db(pg.ALIAS, names, [row[i] for i in positions])
        for populator in populators:
            populator.populate(row, obj)
        yield obj


def test_resolved_nested_masks_and_repeated_author_joins(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Comment)
    comments = Comment.objects.using(pg.ALIAS)
    comments.create(
        author=Author.objects.using(pg.ALIAS).get(name="Bob"),
        post=BlogPost.objects.using(pg.ALIAS).get(title="Loops"),
        text="Hi",
    )
    qs = comments.select_related("author", "post__author").only(
        "text", "author__name", "post__title", "post__author__email"
    )

    def snapshot(row):
        author = row._state.fields_cache["author"]
        post = row._state.fields_cache["post"]
        writer = post._state.fields_cache["author"]
        return (
            row.text,
            author.name,
            post.title,
            writer.email,
            author.get_deferred_fields(),
            post.get_deferred_fields(),
            writer.get_deferred_fields(),
        )

    assert [snapshot(row) for row in resolved_rows(qs.all())] == [snapshot(row) for row in qs]


def test_resolved_reverse_one_to_one_caches_missing_and_present_relations(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(User)
        editor.create_model(UserProfile)
    users = User.objects.using(pg.ALIAS)
    ada = users.create(username="ada", email="ada@example.com")
    users.create(username="bob", email="bob@example.com")
    UserProfile.objects.using(pg.ALIAS).create(user=ada, bio="Ada bio")
    qs = users.select_related("profile").order_by("username")
    first, second = resolved_rows(qs)
    profile = first._state.fields_cache["profile"]
    assert profile.bio == "Ada bio"
    assert profile._state.fields_cache["user"] is first
    assert second._state.fields_cache["profile"] is None


def test_resolved_filtered_relation_hydrates_matches_and_keeps_empty_rows(on_loop):
    published = models.FilteredRelation("posts", condition=models.Q(posts__published=True))
    qs = Author.objects.using(pg.ALIAS).annotate(chosen=published).select_related("chosen").order_by("name")

    def snapshot(rows):
        result = []
        for author in rows:
            post = getattr(author, "chosen", None)
            if post is not None:
                assert post._state.fields_cache["author"] is author
            result.append((author.name, post.title if post is not None else None))
        return result

    assert snapshot(resolved_rows(qs.all())) == snapshot(qs) == [("Ada", "Loops"), ("Bob", "Pools"), ("Cy", None)]


@isolate_apps("tests")
def test_resolved_grandchild_reuses_ancestor_columns(on_loop):
    class Publication(models.Model):
        title = models.TextField()

        class Meta:
            app_label = "tests"

    class Review(Publication):
        score = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Featured(Review):
        note = models.TextField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Publication, Review, Featured):
            editor.create_model(model)
    featured = Featured.objects.using(pg.ALIAS)
    featured.create(title="First", score=3, note="pick")
    Review.objects.using(pg.ALIAS).create(title="Second", score=2)
    qs = Publication.objects.using(pg.ALIAS).select_related("review__featured").order_by("title")
    first, second = resolved_rows(qs)
    review = first._state.fields_cache["review"]
    child = review._state.fields_cache["featured"]
    assert (child.title, child.score, child.note) == ("First", 3, "pick")
    assert second._state.fields_cache["review"]._state.fields_cache["featured"] is None
    # Starting at the child requires joining its ancestors in the other direction.
    (child,) = resolved_rows(featured.all())
    assert (child.title, child.score, child.note) == ("First", 3, "pick")


def test_prebuilt_filtered_alias_through_sync_to_async(on_loop, handoffs):
    api = BoltAPI()
    published = models.FilteredRelation("posts", condition=models.Q(posts__published=True))
    qs = Author.objects.using(pg.ALIAS).annotate(chosen=published).select_related("chosen").order_by("name")

    @api.get("/prebuilt")
    async def prebuilt():
        handoffs.clear()
        authors = await sync_to_async(list)(qs)
        assert handoffs == []
        return [[author.name, getattr(getattr(author, "chosen", None), "title", None)] for author in authors]

    with TestClient(api) as client:
        response = client.get("/prebuilt")
        assert response.status_code == 200, response.text
        assert response.json() == [["Ada", "Loops"], ["Bob", "Pools"], ["Cy", None]]
