"""A materialized or joined bulk UPDATE keeps literal and expression assignments together."""

from __future__ import annotations

import threading

import pytest
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat
from django.test import override_settings

from django_bolt import BoltAPI, _orm_native_writes, async_orm
from tests.test_models import BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("joined", [True, False])
@pytest.mark.parametrize("mixed", [True, False])
@override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True)
def test_prepared_bulk_case_uses_one_native_renderer_on_the_loop(on_loop, joined, mixed):
    api = BoltAPI()
    target = BlogPost.objects.using(pg.ALIAS)
    if joined:
        target = target.filter(author__name="Ada")
    first, second, last = BlogPost.objects.using(pg.ALIAS).order_by("pk")
    first.content = "first %s '"
    second.content = "second"
    last.content = "third"
    first.title = Case(When(title="Loops", then=Concat("title", Value("!"))), default=F("title")) if mixed else "Loops!"
    second.title = "Lanes!"
    last.title = "Pools!"
    duplicate = BlogPost(pk=first.pk, title="ignored", content="ignored")
    expected = [("Loops!", first.content), ("Lanes!", "second"), ("Pools", "text") if joined else ("Pools!", "third")]

    @api.get("/read")
    async def read():
        async with async_orm.transaction(using=pg.ALIAS):
            with trace_compilation(builder=_orm_native_writes.compile_bulk_update) as compiled, compiled_natively():
                count = await target.abulk_update([first, duplicate, second, last], ["content", "title"])
            assert count == (2 if joined else 3)
            # An unrestricted literal batch can go straight to the Rust builder.
            # Joined targets and expression assignments need a resolved UpdateQuery.
            renderer = "SQLUpdateCompiler" if joined or mixed else "compile_bulk_update"
            assert compiled == [(renderer, threading.get_ident())]
            rows = BlogPost.objects.using(pg.ALIAS).order_by("pk").values_list("title", "content")
            assert [row async for row in rows] == expected
        return {"ok": True}

    check(api)
