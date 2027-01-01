"""SQL set operations keep each operand's filters, projection and slice."""

from __future__ import annotations

import django
import pytest
from django.core.exceptions import FieldError
from django.db import NotSupportedError, ProgrammingError
from django.db.models import F, Q
from django.db.models.functions import Length
from django.test import override_settings

from django_bolt import BoltAPI
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def queries():
    authors = Author.objects.using(pg.ALIAS)
    left = authors.filter(name__in=["Ada", "Bob"])
    right = authors.filter(name__in=["Bob", "Cy"])
    empty = authors.filter(pk__in=[])
    yield left.union(right, left).order_by("name")
    yield left.union(right, all=True).order_by("-name").values_list("name", flat=True)
    yield left.intersection(right, authors).values_list("name", "email")
    yield left.union(right).values_list("name").order_by("pk")
    yield left.intersection(right).values("name").order_by("email")
    yield right.difference(left).values("name")
    yield left.difference(right).union(right.difference(left)).order_by("name")
    yield left.order_by("-name")[:1].union(right.order_by("-name")[:1]).order_by("pk")[1:]
    yield left.union(right).order_by("pk")[1:]
    yield left.union(empty).order_by("pk")[:2]
    yield empty.union(empty)
    yield empty.intersection(left)
    yield right.difference(empty).order_by("name")
    yield empty.difference(right)
    yield authors.values("name").filter(name="Ada").union(right.values("name")).order_by("name")
    yield pg._posts().filter(published=True).union(pg._posts().filter(published=False)).order_by("title")
    posts = pg._posts().filter(published=True).values_list("title", flat=True)
    ada = pg._posts().filter(author__name="Ada").values_list("title", flat=True)
    yield posts.union(ada).order_by("title")
    yield ada.intersection(posts).order_by("title")


def test_compound_reads_and_replay_match_django(on_loop):
    expected = [(qs.count(), qs.exists(), list(qs)) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for i, (qs, (count, exists, rows)) in enumerate(zip(queries(), expected, strict=True)):
                assert await qs.acount() == count, i
                assert await qs.aexists() == exists, i
                assert [row async for row in qs] == rows, i
                assert not calls, (i, calls)
        for qs, (_, _, rows) in zip(queries(), expected, strict=True):
            # .query must materialize the original input operands independently.
            assert qs.query.combinator
            assert [row async for row in qs] == rows
        return {"ok": True}

    check(api)


def test_alias_shadows_generated_column_in_combined_ordering(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).annotate(col1=-F("pk"))
        combined = authors.filter(name="Ada").union(authors.filter(name="Bob"))
        for order, expected in (("col1", ["Bob", "Ada"]), (F("col1").desc(), ["Ada", "Bob"])):
            ordered = combined.order_by(order)
            assert ordered.query.combinator == "union"
            with django_calls() as calls:
                rows = [row async for row in ordered]
                assert [row.name for row in rows] == expected
                assert all(row.col1 == -row.pk for row in rows)
            assert calls["SQLCompiler.as_sql"] == 0, calls
        return {"ok": True}

    check(api)


def test_combined_single_row_and_fallback(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS)
            left = authors.filter(name__in=["Ada", "Bob"])
            right = authors.filter(name__in=["Bob", "Cy"])
            assert left.union() is left
            both = left.union(right).order_by("name")
            assert (await both.afirst()).name == "Ada"
            assert (await both.alast()).name == "Cy"
            assert (await left.intersection(right).aget()).name == "Bob"
            assert (await left.difference(right).aget()).name == "Ada"
            with pytest.raises(Author.MultipleObjectsReturned):
                await both.aget()
            with pytest.raises(Author.DoesNotExist):
                await left.difference(left).aget()
        assert not calls, calls
        # Expression ordering takes over from a valid compound plan.
        fallback = both.order_by(F("name").desc())
        assert [row.name async for row in fallback] == ["Cy", "Bob", "Ada"]
        assert [row.name async for row in both] == ["Ada", "Bob", "Cy"]
        return {"ok": True}

    check(api)


@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_combined_query_restrictions_apply_to_native_plans(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        for operation in ("union", "intersection", "difference"):

            def combined(authors=authors, operation=operation):
                return getattr(authors, operation)(authors)

            with pytest.raises(NotSupportedError, match=operation):
                await combined().aget(name="Ada")
            with pytest.raises(NotSupportedError, match=operation):
                await combined().aupdate(name="Other")
            with pytest.raises(NotSupportedError, match=operation):
                await combined().adelete()
            with pytest.raises(NotSupportedError, match=operation):
                combined().filter(name="Ada")
            with pytest.raises(NotSupportedError, match=operation):
                combined().distinct()
            with pytest.raises(NotSupportedError, match=operation):
                combined().select_related()
        assert [row.name async for row in authors.order_by("name")] == ["Ada", "Bob", "Cy"]
        return {"ok": True}

    check(api)


def test_sliced_union_count_preserves_version_specific_ordering_validation(on_loop):
    def ordered():
        authors = Author.objects.using(pg.ALIAS)
        return authors.filter(name="Ada").union(authors.filter(name="Bob")).order_by("name")[1:]

    # Django 5.2 and 6.0 raise while adding the ORDER BY column to the
    # primary-key-only subquery used for count(). 6.1 accepts it.
    try:
        expected = ordered().count()
    except TypeError as error:
        expected = str(error)
    rows = list(ordered())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        if isinstance(expected, str):
            with pytest.raises(TypeError) as caught:
                await ordered().acount()
            assert str(caught.value) == expected
        else:
            assert await ordered().acount() == expected
        assert [row async for row in ordered()] == rows
        return {"ok": True}

    check(api)


def test_single_remaining_operand_preserves_postgres_validation(on_loop):
    def inputs():
        authors = Author.objects.using(pg.ALIAS)
        return authors.order_by("-pk")[1:3], authors.filter(pk__in=[])

    # Django elides the empty operand, leaving PostgreSQL to validate the
    # outer clauses against the remaining component's ORDER BY and LIMIT.
    left, empty = inputs()
    with pytest.raises(ProgrammingError) as ordered:
        list(left.union(empty).order_by("name"))
    with pytest.raises(ProgrammingError) as limited:
        left.difference(empty).exists()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            left, empty = inputs()
            with pytest.raises(ProgrammingError) as actual:
                _ = [row async for row in left.union(empty).order_by("name")]
            assert str(actual.value).splitlines()[0] == str(ordered.value).splitlines()[0]
            with pytest.raises(ProgrammingError) as actual:
                await left.difference(empty).aexists()
            assert str(actual.value).splitlines()[0] == str(limited.value).splitlines()[0]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_compound_projection_width_matches_the_iterable(on_loop):
    def projections():
        authors = Author.objects.using(pg.ALIAS)
        combined = authors.union(authors)
        # values() de-duplicates keys before adding any hidden columns.
        yield combined.values("name", "name").order_by("name")
        yield combined.order_by("pk").values("name", "name")
        distinct = authors.distinct()
        yield distinct.union(distinct).order_by("email", "pk").values_list("name")
        if django.VERSION >= (6, 1):
            # An implicit model projection accepts extra columns on 6.1.
            yield authors.union(authors, all=True).order_by(Length("name"), "name")

    expected = [list(qs) for qs in projections()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for qs, rows in zip(projections(), expected, strict=True):
            assert [row async for row in qs] == rows
        return {"ok": True}

    check(api)


def test_nested_operators_preserve_projection_validation(on_loop):
    def nested():
        authors = Author.objects.using(pg.ALIAS)
        projected = authors.values("pk", "name")
        mixed = projected.union(projected.intersection(projected))
        repeated = authors.union(authors).union(authors).values("name").order_by("pk")
        return mixed, repeated

    # exists() only projects a constant recursively through UNION arms.
    # An INTERSECT operand still compares its own two-column projection.
    mixed, repeated = nested()
    with pytest.raises(ProgrammingError) as width:
        mixed.exists()
    with pytest.raises(FieldError) as hidden:
        list(repeated)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        mixed, repeated = nested()
        with pytest.raises(ProgrammingError) as actual:
            await mixed.aexists()
        assert str(actual.value).splitlines()[0] == str(width.value).splitlines()[0]
        with pytest.raises(FieldError) as actual:
            _ = [row async for row in repeated]
        assert str(actual.value) == str(hidden.value)
        return {"ok": True}

    check(api)


def test_union_exists_clears_ordering_joins_from_sliced_operands(on_loop):
    def ordered():
        authors = Author.objects.using(pg.ALIAS)
        # Ada has two posts. The reverse relation is used only for ordering,
        # so Query.exists(limit=False) drops its join and leaves three authors.
        return authors.order_by("posts__title")[:8].union(authors.filter(pk__in=[]), all=True)[3:]

    expected = ordered().exists()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            assert await ordered().aexists() == expected
            assert not calls, calls
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("resolve_first", [False, True])
def test_combination_observes_operand_edits_until_cloned(on_loop, resolve_first):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = Author.objects.using(pg.ALIAS).values_list("name", flat=True)
        left = names.filter(name__in=["Ada", "Bob"])
        right = names.filter(name="Cy")
        combined = left.union(right)
        ordered = combined.order_by("name")
        if resolve_first:
            assert combined.query.combinator == "union"
        left.query.add_q(Q(name="Ada"))
        right.query.add_q(Q(name="Bob"))
        # Django 6.1 clones the right operand to remove its ordering.
        expected = ["Ada", "Cy"] if django.VERSION >= (6, 1) else ["Ada"]
        assert sorted([name async for name in combined]) == expected
        assert [name async for name in ordered] == ["Ada", "Bob", "Cy"]
        return {"ok": True}

    check(api)


def test_combination_clones_still_share_lookup_values(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        names = Author.objects.using(pg.ALIAS).values_list("name", flat=True)
        left = names.filter(name="Ada")
        right = names.filter(name="Bob")
        combined = left.union(right)
        ordered = combined.order_by("name")
        left.query.where.children[0].rhs = "Cy"
        right.query.where.children[0].rhs = "Ada"
        assert [name async for name in ordered] == ["Ada", "Cy"]
        assert sorted([name async for name in combined]) == ["Ada", "Cy"]
        return {"ok": True}

    check(api)
