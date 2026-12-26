"""Public iteration must respect changes to Django's row conversion hooks."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models import Count

from django_bolt import BoltAPI
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


@pytest.mark.parametrize("hook", ["results_iter", "composite_fields"])
def test_public_iteration_observes_late_row_hooks(on_loop, monkeypatch, hook):
    authors = Author.objects.using(pg.ALIAS).filter(name="Ada").values_list("name", flat=True)
    original = SQLCompiler.results_iter
    api = BoltAPI()

    def uppercase(rows):
        for row in rows:
            yield (row[0].upper(),)

    @api.get("/read")
    async def read():
        assert [name async for name in authors.all()] == ["Ada"]
        with monkeypatch.context() as patch:
            if hook == "results_iter":
                patch.setattr(SQLCompiler, "results_iter", lambda *args, **kwargs: uppercase(original(*args, **kwargs)))
            else:
                patch.setattr(SQLCompiler, "has_composite_fields", lambda _self, _fields: True)
                patch.setattr(SQLCompiler, "composite_fields_to_tuples", lambda _self, rows, _fields: uppercase(rows))
            assert [name async for name in authors.all()] == ["ADA"]
            assert await authors.aget(pk=1) == "ADA"
        assert [name async for name in authors.all()] == ["Ada"]
        return {"ok": True}

    check(api)


def test_result_hook_sees_empty_rows_and_a_single_stream(on_loop, monkeypatch):
    names = Author.objects.using(pg.ALIAS).order_by("name").values_list("name", flat=True)
    original = SQLCompiler.results_iter
    api = BoltAPI()

    def numbered(*args, **kwargs):
        count = 0
        for count, row in enumerate(original(*args, **kwargs), 1):
            yield (f"{count}. {row[0]}",)
        if not count:
            yield ("No authors",)

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(SQLCompiler, "results_iter", numbered)
            assert [name async for name in names.filter(name="Missing")] == ["No authors"]
            assert [name async for name in names.aiterator(chunk_size=1)] == ["1. Ada", "2. Bob", "3. Cy"]
        return {"ok": True}

    check(api)


def test_iteration_observes_late_aggregate_converter(on_loop, monkeypatch):
    original = SQLCompiler.apply_converters
    api = BoltAPI()

    def increment(self, rows, converters):
        for row in original(self, rows, converters):
            yield (row[0] + 1,)

    @api.get("/read")
    async def read():
        posts = BlogPost.objects.using(pg.ALIAS).order_by("published")
        counts = posts.values("published").annotate(n=Count("pk")).values_list("n", flat=True)
        assert [n async for n in counts.all()] == [1, 2]
        with monkeypatch.context() as patch:
            patch.setattr(SQLCompiler, "apply_converters", increment)
            assert [n async for n in counts.all()] == [2, 3]
        assert [n async for n in counts.all()] == [1, 2]
        return {"ok": True}

    check(api)
