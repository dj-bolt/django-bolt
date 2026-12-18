"""Compare grouped predicates, their parameters, and replay against PostgreSQL."""

from __future__ import annotations

import pytest
from django.db import ProgrammingError, connections
from django.db.models import Count, F, Q

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_multivalued import compare_with_django
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_mixed_aggregate_and_model_predicates(on_loop):
    def queries():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        counts = authors.annotate(n=Count("posts"), live=Count("posts", filter=Q(posts__published=True)))
        same = Q(n=F("live"))
        missing = Q(n=0)
        return {
            "separate where and having": counts.filter(~Q(name="Cy") & same).values_list("name", "n", "live"),
            "either group": counts.filter(same | Q(name="Ada")).values_list("name", "live"),
            "negated or": counts.exclude(missing | Q(name="Ada")).values_list("name"),
            "negated and": counts.exclude(same & Q(name="Bob")).values_list("name"),
            "expression rhs": counts.filter(Q(n__gt=F("live") + 0) | missing).values_list("name", "n", "live"),
            "empty branch": counts.filter(Q(live__in=[]) | Q(name="Cy")).values_list("name"),
        }

    compare_with_django(queries)


def test_correlated_exclusion_groups_by_existence(on_loop):
    # Bob and Cy both have a published post and neither has a post named
    # Lanes. Grouping by author_id would incorrectly split their two rows.
    cy = Author.objects.using(pg.ALIAS).get(name="Cy")
    post = BlogPost.objects.using(pg.ALIAS).create(title="Third", content="text", author=cy, published=True)
    post.tags.add(Tag.objects.using(pg.ALIAS).get(name="rust"))

    def queries():
        posts = BlogPost.objects.using(pg.ALIAS).values("published").annotate(n=Count("tags"))
        grouped = posts.values_list("published", "n").order_by("published", "n")
        lanes = Q(author__posts__title="Lanes")
        return {
            "exclude group": grouped.exclude(lanes & Q(n__gte=1)),
            "keep group": grouped.filter(~(lanes & Q(n__gte=2))),
        }

    wrapper = connections[pg.ALIAS]
    if not wrapper.settings_dict["OPTIONS"].get("server_side_binding"):
        compare_with_django(queries)
        return

    # PostgreSQL sees different placeholders for the same parameterized
    # EXISTS in GROUP BY and HAVING. Check the database error as well.
    with pytest.raises(ProgrammingError) as django_error:
        queries()["exclude group"].count()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        query = queries()["exclude group"]
        assert _orm_native.compile_select(query, connections[pg.ALIAS], "count") is not None
        with pytest.raises(ProgrammingError) as native_error:
            await query.acount()
        assert native_error.value.__cause__.sqlstate == django_error.value.__cause__.sqlstate == "42803"
        return {"ok": True}

    check(api)
