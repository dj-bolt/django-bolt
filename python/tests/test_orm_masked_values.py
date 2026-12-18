"""A hidden literal needs no parameter adaptation unless another clause uses it."""

from __future__ import annotations

import json

import pytest
from django.db import models
from django.db.models.lookups import Exact
from django.db.models.sql.query import Query

from django_bolt._orm_eligibility import can_compile_query
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item
from .test_orm_resolved_json import statement

postgres = functions.postgres


class Encoder(json.JSONEncoder):
    def encode(self, value):
        raise AssertionError("A user encoder must never run during eligibility")


class ApplicationField(models.TextField):
    def get_db_prep_value(self, *args, **kwargs):
        raise AssertionError("Hidden literals are never bound")


def literal():
    return models.Value({"name": "Bolt"}, output_field=models.JSONField(encoder=Encoder))


def expressions():
    query = Query(None)
    query.add_annotation(literal(), "secret", select=False)
    query.add_annotation(models.Value({"name": "Django"}, output_field=models.JSONField()), "data", select=False)
    query.add_annotation(models.Value(1), "result")
    query.add_q(models.Q(data__name="Django"))
    return query


@pytest.mark.parametrize("hidden", [literal(), models.Value("private", output_field=ApplicationField())])
def test_model_query_ignores_unused_literals_only_for_sql(postgres, hidden):
    rows = Item.objects.alias(secret=hidden).filter(label="public").order_by()
    assert not can_compile_query(rows.query)
    functions.check(postgres, rows)
    assert not can_compile_query(rows.annotate(copy=models.F("secret")).query, sql_only=True)


def test_expression_query_matches_django_and_rechecks_mutated_mask(postgres):
    query = expressions()
    expected = statement(query.clone().get_compiler(connection=postgres).as_sql(), postgres)
    assert statement(compile_statement(query.get_compiler(connection=postgres)), postgres) == expected
    query.set_annotation_mask({"secret", "result"})
    assert compile_statement(query.get_compiler(connection=postgres)) is None
    query.set_annotation_mask({"result"})
    assert statement(compile_statement(query.get_compiler(connection=postgres)), postgres) == expected
    assert postgres.connection is None


@pytest.mark.parametrize(
    "path",
    [
        "predicate",
        "derived",
        "cached",
        "select",
        "selected",
        "ordering",
        "distinct",
        "group",
        "unresolved",
        "outer_ref",
        "subquery",
    ],
)
def test_every_reachable_reference_to_an_unsafe_literal_stays_on_worker(postgres, path):
    query = expressions()
    secret = query.annotations["secret"]
    if path == "predicate":
        query.add_q(models.Q(secret__name="Bolt"))
    elif path == "derived":
        query.add_annotation(models.F("secret"), "copy")
    elif path == "cached":
        query._annotation_select_cache = {"cached": secret}
    elif path == "select":
        query.select = (secret,)
    elif path == "selected":
        query.selected = {"visible": "secret"}
    elif path == "ordering":
        query.order_by = ("secret",)
    elif path == "distinct":
        query.distinct_fields = ("secret",)
    elif path == "group":
        query.group_by = (secret,)
    elif path == "subquery":
        query = Item.objects.filter(models.Exists(query)).query
    else:
        reference = models.F if path == "unresolved" else models.OuterRef
        query.where.children.append(Exact(reference("secret"), models.Value(1)))
    assert not can_compile_query(query, sql_only=True)
    assert compile_statement(query.get_compiler(connection=postgres)) is None
    assert postgres.connection is None


@pytest.mark.parametrize(
    "hook", ["annotation_select", "annotation_select_mask", "_annotation_select_cache", "selected"]
)
def test_annotation_selection_hook_is_respected_before_reading_mask(postgres, monkeypatch, hook):
    query = expressions()
    compiler = query.get_compiler(connection=postgres)

    def unexpected(*args):
        raise AssertionError("Eligibility tried to invoke an application selection hook")

    monkeypatch.setattr(Query, hook, property(unexpected))
    assert compile_statement(compiler) is None
