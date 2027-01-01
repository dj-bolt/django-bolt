"""Late ORDER BY expressions use the same database as the surrounding query."""

from __future__ import annotations

import pytest
from django.db.models import Case, Count, Q, QuerySet, Value, When
from django.db.models.lookups import Exact, IntegerFieldExact
from django.db.models.sql import Query

from django_bolt import BoltAPI
from django_bolt._orm_eligibility import can_compile_query
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


def sorted_posts(authors):
    sort_key = Case(When(author__in=authors, then=0), default=1)
    return pg._posts().order_by(sort_key, "title").values_list("title", flat=True)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_case_membership_preserves_queryset_and_database(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        matching = Author.objects.using(pg.ALIAS).filter(name="Bob")
        with django_calls() as calls:
            for authors in (matching, matching.values("pk"), matching.annotate(extra=Value(1)).values("pk")):
                rows = sorted_posts(authors)
                original = authors._query
                assert can_compile_query(rows.query, sql_only=True)
                assert authors._query is original
                assert [title async for title in rows] == ["Pools", "Lanes", "Loops"]
                assert authors._result_cache is None
            other = Author.objects.using("another").filter(name="Bob")
            with pytest.raises(ValueError, match="different databases"):
                _ = [title async for title in sorted_posts(other)]
            assert other._result_cache is None
        assert calls["SQLCompiler.as_sql"] == 0
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 3
        return {"ok": True}

    check(api)


def test_case_preflight_does_not_prepare_a_replaced_lookup(on_loop, monkeypatch):
    api = BoltAPI()

    def unexpected(*args, **kwargs):
        pytest.fail("Eligibility eagerly constructed a replaced lookup.")

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).filter(name="Bob")
        rows = sorted_posts(authors)
        original = authors._query
        with monkeypatch.context() as patch:
            patch.setattr(Exact, "__init__", unexpected)
            assert not can_compile_query(rows.query, sql_only=True)
        assert authors._query is original
        assert authors._result_cache is None
        assert [title async for title in rows] == ["Pools", "Lanes", "Loops"]
        return {"ok": True}

    check(api)


def author_operands():
    authors = Author.objects.using(pg.ALIAS)
    bob = authors.filter(name="Bob")
    other = authors.filter(name="Cy")
    posts = pg._posts()
    by_title = posts.filter(title="Pools").values("author_id")
    yield bob.values("pk").union(other.values("pk"))
    yield bob.union(other, all=True).order_by("pk").values("pk")[:1]
    yield bob.intersection(authors).values("pk")
    yield bob.difference(other).values("pk")
    yield authors.filter(posts__title="Pools")
    yield authors.exclude(posts__title="Loops")
    yield posts.filter(author__name="Bob").values("author_id")
    yield bob.values("pk").annotate(n=Count("*")).filter(n__gt=0).values("pk")
    yield authors.values("pk").annotate(n=Count("posts")).filter(n=1).values("pk")
    yield (authors.values("pk").annotate(n=Count("posts", filter=Q(posts__title="Pools"))).filter(n__gt=0).values("pk"))
    yield authors.filter(pk__in=by_title)
    yield authors.filter(pk__in=posts.filter(author__in=bob).values("author_id"))
    yield authors.filter(pk__in=by_title).union(other).values("pk")


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_case_nested_plans_match_django(on_loop, loop_selects):
    expected = [list(sorted_posts(authors)) for authors in author_operands()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for authors, titles in zip(author_operands(), expected, strict=True):
                rows = sorted_posts(authors)
                original = authors._query
                assert can_compile_query(rows.query, sql_only=True)
                assert authors._query is original
                assert [title async for title in rows] == titles
                assert authors._result_cache is None
            inner = pg._posts().using("another").filter(published=True).values("author_id")
            other = Author.objects.using(pg.ALIAS).filter(pk__in=inner)
            with pytest.raises(ValueError, match="different databases"):
                _ = [title async for title in sorted_posts(other)]
        assert calls["SQLCompiler.as_sql"] == 0
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * len(expected)
        return {"ok": True}

    check(api)


def test_case_nested_plans_recheck_live_hooks(on_loop, monkeypatch):
    api = BoltAPI()

    def unexpected(*args, **kwargs):
        pytest.fail("Eligibility called an application hook while inspecting a pending plan.")

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        bob = authors.filter(name="Bob")
        by_title = pg._posts().filter(title="Pools").values("author_id")
        for source, owner, method in (
            (bob.union(authors).values("pk"), Query, "clear_limits"),
            (authors.filter(pk__in=by_title), QuerySet, "all"),
            (authors.values("pk").annotate(n=Count("posts")).filter(n=1).values("pk"), Count, "__init__"),
            (authors.filter(posts__title="Pools"), Exact, "__init__"),
            (authors.filter(created_at__date__month=1), IntegerFieldExact, "__init__"),
        ):
            query = sorted_posts(source).query
            with monkeypatch.context() as patch:
                patch.setattr(owner, method, unexpected)
                assert not can_compile_query(query, sql_only=True)
            assert source._result_cache is None
        return {"ok": True}

    check(api)
