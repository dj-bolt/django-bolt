"""Compare multi-valued relationship filters to synchronous Django on the same data."""

from __future__ import annotations

import pytest
from django.db import connections
from django.db.models import Count, Q

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def compare_with_django(queries):
    # Evaluate the controls synchronously, outside the Bolt request. Capture
    # count and exists before iteration fills the QuerySet's result cache.
    expected = {name: (qs.count(), qs.exists(), list(qs)) for name, qs in queries().items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name, qs in queries().items():
            count, exists, rows = expected[name]
            replay = qs.all()
            assert await qs.acount() == count, name
            assert await qs.aexists() is exists, name
            assert [row async for row in qs] == rows, name
            # Reading .query on a clone must preserve every filter scope.
            _ = replay.query
            assert [row async for row in replay] == rows, name
        # Check native coverage independently, with fresh QuerySets. Counts
        # and existence checks on the evaluated QuerySets would use the cache.
        wrapper = connections[pg.ALIAS]
        unsupported = [
            (name, terminal)
            for name, qs in queries().items()
            for terminal in ("all", "count", "exists")
            if _orm_native.compile_select(qs, wrapper, terminal) is None
        ]
        assert not unsupported
        return {"ok": True}

    check(api)


def test_reverse_filters_match_the_same_post_only_in_one_clause(on_loop):
    def queries():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        # Ada has two posts. Only "Loops" is published.
        both = authors.filter(posts__title__in=["Loops", "Lanes"])
        published = both.filter(posts__published=True)
        return {
            "same post": authors.filter(posts__published=False, posts__title="Loops").values_list("name"),
            "different posts": authors.filter(posts__published=False).filter(posts__title="Loops").values_list("name"),
            "duplicate matches": published.values_list("name", "posts__title"),
            "third filter": published.filter(posts__published=False).values_list("name", "posts__title"),
            "projection first": authors.values_list("name", "posts__title")
            .filter(posts__published=True)
            .order_by("name", "posts__title"),
        }

    compare_with_django(queries)


@pytest.fixture
def untagged_post(on_loop):
    bob = Author.objects.using(pg.ALIAS).get(name="Bob")
    return BlogPost.objects.using(pg.ALIAS).create(title="Plain", content="text", author=bob)


def test_many_to_many_negation_respects_predicate_order_and_missing_tags(untagged_post):
    def queries():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
        rust, django = Q(tags__name="rust"), Q(tags__name="django")
        return {
            "exclude both tags": posts.exclude(rust & django).values_list("title"),
            "exclude each tag": posts.exclude(rust).exclude(django).values_list("title"),
            "exclude after matching": posts.filter(rust).exclude(django).values_list("title"),
            "positive first": posts.filter(rust & ~django).values_list("title"),
            "negative first": posts.filter(~django & rust).values_list("title"),
            "no matching tags": posts.filter(~Q(tags__name__in=["rust", "django"])).values_list("title"),
            "has tags": posts.exclude(tags__pk__isnull=True).values_list("title"),
        }

    compare_with_django(queries)


def test_nested_reverse_and_many_to_many_filters_preserve_empty_relations_and_groups(untagged_post):
    def queries():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        # Bob has a tagged post and an untagged one. Cy has no posts.
        rust = Q(posts__tags__name="rust")
        missing = Q(posts__tags__pk__isnull=True)
        return {
            "missing post or tag": authors.filter(missing).values_list("name"),
            "exclude missing": authors.exclude(missing).values_list("name"),
            "exclude after matching": authors.filter(rust).exclude(missing).values_list("name"),
            "match in another post": authors.filter(rust).filter(missing).values_list("name"),
            "group before filtering": authors.annotate(n=Count("posts")).filter(rust).values_list("name", "n"),
            "group after filtering": authors.filter(rust)
            .filter(missing)
            .annotate(n=Count("posts"))
            .values_list("name", "n"),
        }

    compare_with_django(queries)
