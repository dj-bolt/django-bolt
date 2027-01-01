"""Keep scalar enum identity and the same psycopg dumpers in native statements."""

from __future__ import annotations

import threading
from enum import IntEnum, StrEnum

import pytest
from asgiref.sync import sync_to_async
from django.db import models
from django.utils.translation import gettext_lazy

from django_bolt import BoltAPI
from django_bolt._orm_eligibility import can_bind, safe_value

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects


class Title(models.TextChoices):
    FIRST = "Loops", gettext_lazy("First")
    LAST = "Pools", "Last"


class Code(models.IntegerChoices):
    FIRST = 1, "First"
    LAST = 2, "Last"


class Token(StrEnum):
    FIRST = "Loops"
    LAST = "Pools"


class Number(IntEnum):
    FIRST = 1
    LAST = 2


@pytest.mark.postgres
@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
@pytest.mark.parametrize(("text", "number"), [(Title, Code), (Token, Number)])
def test_enum_sql_and_driver_preserve_member_values(on_loop, loop_selects, text, number):
    def titles():
        return (
            pg._posts()
            .filter(title__in=[text.FIRST, text.LAST, text.FIRST])
            .annotate(
                kind=models.Case(
                    models.When(title__iexact=text.FIRST, then=models.Value(number.FIRST)),
                    default=models.Value(number.LAST),
                )
            )
            .values_list("title", "kind")
            .order_by("kind")
        )

    api = BoltAPI()

    @api.get("/read")
    async def read():
        expected = [("Loops", 1), ("Pools", 2)]
        with trace_compilation() as compiled, django_calls() as calls:
            assert await sync_to_async(lambda: list(titles()))() == expected
            assert [row async for row in titles()] == expected
        assert [name for name, _ in compiled] == ["handoff", "SQLCompiler", "SQLCompiler"]
        assert compiled[0][1] != threading.get_ident()
        assert [thread for _, thread in compiled[1:]] == [threading.get_ident()] * 2
        assert not calls["SQLCompiler.as_sql"]
        assert len(loop_selects) == 2
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("value", [Title.FIRST, Code.FIRST, Token.FIRST, Number.FIRST], ids=lambda v: type(v).__name__)
@pytest.mark.parametrize("method", ["as_sql", "resolve_expression", "replace", "__str__", "__hash__", "__getattr__"])
def test_live_enum_overrides_are_never_bound_during_validation(value, method, monkeypatch):
    def trap(*args):
        raise AssertionError("invoked an application hook on an enum")

    assert can_bind([value], None)
    with monkeypatch.context() as patch:
        patch.setattr(type(value), method, trap, raising=False)
        assert not safe_value(value)
        assert not can_bind([value], None)
    assert can_bind([value], None)


def test_custom_enum_mixin_and_member_are_opaque(monkeypatch):
    class Mixin:
        def replace(self, *args):
            raise AssertionError("called a mixin")

    class Custom(Mixin, models.TextChoices):
        KEY = "k"

    assert not safe_value(Custom.KEY)
    monkeypatch.setattr(Title.FIRST, "as_sql", object(), raising=False)
    assert not safe_value(Title.FIRST)
