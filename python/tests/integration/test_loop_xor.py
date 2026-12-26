"""XOR on nullable comparisons, joined data and groups must agree with Django."""

from __future__ import annotations

from itertools import product

import pytest
from django.db import connections
from django.db.models import Count, Q

from tests.test_models import Author, BlogPost
from tests.test_orm_differential import Item

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_multivalued import compare_with_django

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_xor_nulls_negation_and_empty_operands(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Item)
    rows = []
    for rank, (size, live) in enumerate(product([None, 1, 3], [None, False, True])):
        owner = rows[-1] if rank % 3 else None
        rows.append(
            Item.objects.using(pg.ALIAS).create(rank=rank, size=size, live=live, total=1, weight=0.5, owner=owner)
        )

    def queries():
        items = Item.objects.using(pg.ALIAS).order_by("rank")
        small, active, odd = Q(size__lt=2), Q(live=True), Q(rank__in=[1, 3, 5, 7])
        empty = Q(pk__in=[])
        cases = {
            "nullable": small ^ active,
            "three operands": small ^ active ^ odd,
            "five operands": small ^ active ^ odd ^ Q(rank__gte=4) ^ Q(size__isnull=True),
            "repeated": active ^ small ^ active,
            "negate operands": ~small ^ ~active,
            "negate group": ~(small ^ ~active ^ odd),
            "mixed groups": (small | active) ^ (odd & ~small),
            "nested": ((small ^ active) | odd) ^ ~active,
            "empty": empty ^ active,
            "full": ~empty ^ active,
            "all constants": empty ^ ~empty ^ empty,
            "nullable join": Q(owner__live=True) ^ odd,
            "negated join": ~(Q(owner__live=True) ^ odd),
            "joined conjunction": (Q(owner__live=True) & Q(owner__size=1)) ^ odd,
        }
        cases = {name: items.filter(condition) for name, condition in cases.items()}
        cases["exclude"] = items.exclude(active ^ Q(size__in=[None, 1]))
        return {name: qs.values_list("rank", flat=True) for name, qs in cases.items()}

    compare_with_django(queries)


def test_xor_on_grouped_and_related_rows(on_loop):
    ada = Author.objects.using(pg.ALIAS).get(name="Ada")

    def queries():
        authors = Author.objects.using(pg.ALIAS).order_by("name")
        posts = BlogPost.objects.using(pg.ALIAS).order_by("title")
        grouped = authors.annotate(n=Count("posts"))
        condition = Q(n__gte=2) ^ Q(name="Cy")
        published = Q(posts__published=True)
        return {
            "related instance": posts.filter(Q(author=ada) ^ Q(published=True)).values_list("title"),
            "reverse join": authors.filter(published ^ Q(name="Cy")).values_list("name"),
            "reverse exclusion": authors.exclude(published ^ Q(name="Cy")).values_list("name"),
            "having": grouped.filter(condition).values_list("name", "n"),
            "negated having": grouped.filter(~condition).values_list("name", "n"),
            "aggregate filter": authors.annotate(
                n=Count("posts", filter=published ^ Q(posts__title="Loops"))
            ).values_list("name", "n"),
        }

    compare_with_django(queries)
