"""Worker-owned text coercion must have the same timing as Django."""

from __future__ import annotations

import asyncio
from fractions import Fraction

import pytest
from django.db import models
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Cast
from django.utils.functional import lazy

from django_bolt import _orm_resolved

from . import test_orm_extensions as extensions
from .test_orm_differential import Item

postgres = extensions.postgres


def queries(text):
    literal = Value(text, output_field=models.TextField())
    rows = Item.objects.all()
    return {
        "pattern": rows.filter(label__startswith=text),
        "escaped": rows.filter(label__icontains=text),
        "exact": rows.filter(label__iexact=text),
        "projection": rows.annotate(tag=literal),
        "cast": rows.annotate(tag=Cast(literal, models.CharField())),
        "alias": rows.alias(tag=literal).filter(label=F("tag")),
        "order": rows.order_by(Case(When(Q(label=text) | Q(live=True), then=1), default=0)),
    }


@pytest.mark.parametrize("use_lazy", [True, False])
def test_coercion_occurs_only_in_the_real_worker_statement(postgres, use_lazy):
    calls = []

    def translate():
        calls.append("translated")
        return r"/a%\b_c/東京"

    text = lazy(translate, str)() if use_lazy else Fraction(2, 5)
    for name in queries(text):
        # Query.clone() shares resolved expressions, including cached identity.
        # Exercise the cold and warm paths independently for both compilers.
        stock = queries(text)[name].query
        native = queries(text)[name].query
        calls.clear()
        expected = stock.clone().get_compiler(connection=postgres).as_sql()
        expected_calls = calls.copy()
        calls.clear()
        compiler = native.clone().get_compiler(connection=postgres)
        assert _orm_resolved.compile_statement(compiler) is None, name
        assert not calls
        assert _orm_resolved.compile_statement(compiler, extensions=True) == expected, name
        assert calls == expected_calls, name
        calls.clear()
        expected = stock.clone().get_compiler(connection=postgres).as_sql()
        warm_calls = calls.copy()
        calls.clear()
        compiler = native.clone().get_compiler(connection=postgres)
        assert _orm_resolved.compile_statement(compiler, extensions=True) == expected, name
        assert calls == warm_calls, name


def test_lazy_exception_and_no_speculative_evaluation(postgres):
    calls = []

    def unavailable():
        calls.append("coercion")
        raise LookupError("no translation")

    title = lazy(unavailable, str)()
    qs = Item.objects.filter(label__contains=title)
    compiler = qs.query.get_compiler(connection=postgres)

    async def attempt():
        return _orm_resolved.compile_statement(compiler, extensions=True)

    assert asyncio.run(attempt()) is None
    # If an unrelated projection cannot compile, defer before the first callback.
    bad = qs.annotate(tag=Value(object(), output_field=models.IntegerField()))
    assert _orm_resolved.compile_statement(bad.query.get_compiler(connection=postgres), extensions=True) is None
    assert calls == []
    with pytest.raises(LookupError, match="no translation"):
        _orm_resolved.compile_statement(compiler, extensions=True)
    assert calls == ["coercion"]


def test_opaque_expression_cannot_be_treated_as_text(postgres):
    class Dynamic:
        def __str__(self):
            raise AssertionError("converted during preview")

        def __getattr__(self, name):
            raise AssertionError(f"read {name} during preview")

    query = Item.objects.annotate(tag=Value("fixed", output_field=models.TextField())).query
    query.annotations["tag"].value = Dynamic()
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None
