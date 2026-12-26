"""PostgreSQL evaluates an XOR's OR guard and its CASE sum independently."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db.models import Count, F, Lookup, Q, Value
from django.db.models.functions import Random

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


@pytest.mark.parametrize(
    "predicate",
    [
        Q(chance__lt=0.5) ^ Q(rank=5),
        ~(Q(chance__gte=0.2) ^ Q(live=True) ^ Q(size__lt=3)),
        Q(rank=2) ^ Q(label="red") ^ Q(pk__gt=3) ^ Q(size__gte=1),
        ((Q(chance__lt=0.3) ^ Q(pk=4)) | Q(size__isnull=True)) ^ Q(rank=7),
        ~Q(rank=3, _connector="XOR"),
        ~Q(~Q(pk__in=[]), _connector="XOR"),
        Q(rank=5) ^ Q(pk__in=[]),
        Q(pk__in=[]) ^ Q(rank=5) ^ ~Q(pk__in=[]),
        ~(Q(rank=5) ^ ~Q(pk__in=[])),
        Q(pk__in=[]) ^ ~Q(pk__in=[]),
        ~(Q(pk__in=[]) ^ Q(rank__in=[])),
    ],
)
def test_where_repeats_volatile_expressions_and_binds_in_django_order(postgres, predicate):
    qs = Item.objects.alias(chance=Random()).filter(predicate).values("uid")
    functions.check(postgres, qs)


def test_xor_in_selected_expression_and_aggregate_filter(postgres):
    condition = Q(chance__lt=0.4) ^ Q(label="blue") ^ Q(size__gt=10)
    base = Item.objects.alias(chance=Random())
    functions.check(postgres, base.annotate(visible=condition).values("visible"))
    functions.check(postgres, base.values("live").annotate(n=Count("pk", filter=condition)).order_by())


@pytest.mark.parametrize(
    ("predicate", "error"),
    [
        (Q(pk__in=[]) ^ Q(rank__in=[]), EmptyResultSet),
        (Q(_connector="XOR"), TypeError),
    ],
)
def test_empty_xor_exceptions(postgres, predicate, error):
    if error is EmptyResultSet:
        query = Item.objects.filter(predicate).query
    else:
        query = Item.objects.annotate(visible=predicate).values("visible").query
    with pytest.raises(error) as stock:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(error) as native:
        compile_statement(query.clone().get_compiler(connection=postgres))
    assert native.value.args == stock.value.args


@pytest.mark.parametrize(
    "operands",
    [
        ("first", "second"),
        ("first", "full", "last"),
        ("full", "empty", "last"),
        ("empty", "second", "empty"),
        ("first", "blank", "last"),
        ("empty", "empty"),
        ("first", "error_on_repeat"),
    ],
)
def test_worker_lookup_effects_and_short_circuit_order(postgres, operands):
    calls = []

    class Observe(Lookup):
        lookup_name = "observe"

        def as_postgresql(self, compiler, connection):
            key = self.rhs.value if isinstance(self.rhs, Value) else self.rhs
            calls.append(key)
            if key == "full":
                raise FullResultSet
            if key == "empty":
                raise EmptyResultSet
            if key == "blank":
                return "", ()
            if key == "error_on_repeat" and calls.count(key) == 2:
                raise ValueError("second render")
            return "%s = 1", (len(calls),)

    def compiler():
        predicate = Q(*(Observe(F("label"), key) for key in operands), _connector="XOR")
        return Item.objects.filter(predicate).values("uid").query.get_compiler(connection=postgres)

    def capture(render):
        calls.clear()
        try:
            result = render()
        except (EmptyResultSet, ValueError) as error:
            result = type(error), error.args
        return result, tuple(calls)

    assert compile_statement(compiler()) is None
    assert calls == []
    expected = capture(compiler().as_sql)
    assert capture(lambda: compile_statement(compiler(), extensions=True)) == expected
    assert postgres.connection is None
