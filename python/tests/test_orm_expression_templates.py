"""Django stores an explicit subquery template in different places across releases."""

from __future__ import annotations

import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Case, Exists, OuterRef, Subquery, Value, When

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres


def expressions(*, empty=False):
    child = Item.objects.filter(uid=OuterRef("uid"), rank__gt=2).values("rank").order_by("rank")
    if empty:
        child = child.none()
    return {
        "scalar": Subquery(child[:1], template="COALESCE((%(subquery)s), -1)"),
        "context": Subquery(child[:1], template="COALESCE((%(subquery)s), %(missing)d)", missing=-7),
        "inverse": Exists(child, template="NOT EXISTS(%(subquery)s)"),
        "array": ArraySubquery(child, template="ARRAY[0] || ARRAY(%(subquery)s)"),
        "wrapped": Case(
            When(rank__lt=2, then=Value(-100)),
            When(rank__gt=3, then=Value(-400)),
            default=Value(-200),
            template="ABS(CASE %(cases)s ELSE %(default)s END) + %(bias)d",
            bias=1,
        ),
    }


@pytest.mark.parametrize("name", ["scalar", "context", "inverse", "array", "wrapped"])
@pytest.mark.parametrize("empty", [True, False])
def test_templates_and_typed_bindings_match_stock(postgres, name, empty):
    def compiler():
        expr = expressions(empty=empty)[name]
        return (
            Item.objects.annotate(metric=expr).values("metric").order_by("uid").query.get_compiler(connection=postgres)
        )

    stock, native = compiler(), compiler()
    expected = stock.as_sql()
    actual = compile_statement(native)
    assert actual == expected
    assert list(map(type, actual[1])) == list(map(type, expected[1]))
    assert native.select[0][1] == stock.select[0][1]
    assert native.annotation_col_map == stock.annotation_col_map
    assert postgres.connection is None


@pytest.mark.parametrize("kind", ["case", "subquery"])
def test_template_missing_argument_and_application_interpolation(postgres, kind):
    class Opaque:
        def __str__(self):
            raise AssertionError("An application formatter ran during speculative rendering.")

    def compiler(**extra):
        if kind == "case":
            expr = Case(When(rank=1, then=Value(5)), default=Value(1), template="%(marker)s", **extra)
        else:
            expr = Subquery(Item.objects.order_by().values("rank")[:1], template="%(marker)s", **extra)
        return Item.objects.annotate(n=expr).values("n").query.get_compiler(connection=postgres)

    with pytest.raises(KeyError) as control:
        compiler().as_sql()
    with pytest.raises(KeyError) as actual:
        compile_statement(compiler())
    assert actual.value.args == control.value.args
    assert compile_statement(compiler(marker=Opaque())) is None


def test_empty_case_discards_unused_template(postgres):
    expr = Case(When(rank__in=[], then=Value(2)), default=Value(3), template="%(unused)s")
    q = Item.objects.annotate(number=expr).order_by().values("number").query
    assert (
        compile_statement(q.get_compiler(connection=postgres)) == q.clone().get_compiler(connection=postgres).as_sql()
    )
