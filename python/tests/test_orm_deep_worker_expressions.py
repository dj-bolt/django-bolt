"""Worker SQL hooks inside nested projections, predicates and ordering."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce, Lower
from django.db.models.lookups import Exact

from django_bolt._orm_resolved import compile_statement

from . import test_orm_extensions as extensions
from .test_orm_differential import Item

postgres = extensions.postgres


def nested(expression, wrap=Lower, depth=64):
    for _ in range(depth):
        expression = wrap(expression)
    return expression


@pytest.mark.parametrize("branch", ["shared", "subquery", "condition", "ordering", "literal", "single"])
def test_wrapped_hooks_keep_binding_order_and_callback_counts(postgres, branch):
    events = []

    class Label(models.Func):
        output_field = models.TextField()

        def as_postgresql(self, compiler, connection):
            events.append("label")
            return "%s", ["Blue"]

    class Match(models.Lookup):
        lookup_name = "match"

        def as_postgresql(self, compiler, connection):
            events.append(("match", compiler.query.subquery))
            return "%s = 1", [1]

    class Text:
        def __str__(self):
            events.append("text")
            return "Blue"

    def rows():
        query = Item.objects.filter(uid__gt=3).order_by()
        if branch == "shared":
            return query.annotate(first=nested(Label())).values("first", second=F("first"))
        if branch == "subquery":
            child = Item.objects.filter(Match(F("label"), "blue")).values("label")[:1]
            return query.filter(label=nested(models.Subquery(child)))
        if branch == "condition":
            predicate = Q(Match(F("label"), "blue"))
            checked = nested(predicate, lambda node: Coalesce(node, Value(False), output_field=models.BooleanField()))
            return query.filter(Exact(checked, True))
        if branch == "ordering":
            condition = Q(label=Text())
            for index in range(64):
                term = Q(rank=index)
                condition = condition & term if index % 2 else condition | term
            return query.order_by(Case(When(condition, then=1), default=0))
        literal = Value(Text(), output_field=models.TextField())
        return query.filter(label=nested(literal, depth=1 if branch == "single" else 64))

    # Independent trees retain Django's first-use preparation of lazy values.
    stock = rows().query.get_compiler(connection=postgres)
    worker = rows().query.get_compiler(connection=postgres)
    for _ in range(2):
        events.clear()
        expected = stock.as_sql()
        observed = events.copy()
        assert len(observed) == (2 if branch == "shared" else 1)
        events.clear()
        assert compile_statement(worker) is None
        assert not events
        assert compile_statement(worker, extensions=True) == expected
        assert events == observed
        assert [item[1:] for item in worker.select] == [item[1:] for item in stock.select]
        assert worker.annotation_col_map == stock.annotation_col_map
        assert postgres.connection is None


@pytest.mark.parametrize("branch", ["projection", "operand", "where", "ordering", "sibling"])
def test_worker_declines_before_any_callback_on_invalid_branches(postgres, branch):
    events = []

    class Label(models.Func):
        output_field = models.TextField()

        def as_postgresql(self, compiler, connection):
            events.append("unexpected")
            return "%s", ["Blue"]

    rows = Item.objects.annotate(first=nested(Label()))
    if branch == "projection":
        query = rows.annotate(second=Lower("label")).query
        node = query.annotations["second"]
        node.source_expressions = [node]
    elif branch == "ordering":
        query = rows.order_by(Case(When(label="blue", then=1), default=0)).query
        condition = query.order_by[0].cases[0].condition
        condition.children.append(condition)
    elif branch == "sibling":
        query = rows.annotate(second=Value(object(), output_field=models.IntegerField())).query
    else:
        query = rows.filter(label=Lower("label")).query
        node = query.where.children[0].rhs
        node.source_expressions = [query.where if branch == "where" else node]
    assert compile_statement(query.get_compiler(connection=postgres), extensions=True) is None
    assert not events
