"""Compare iexact expression bindings with Django's PostgreSQL compiler."""

from __future__ import annotations

import pytest
from django.contrib.postgres.fields import ArrayField, HStoreField
from django.contrib.postgres.lookups import Unaccent
from django.contrib.postgres.search import SearchHeadline
from django.db import models
from django.db.models import Case, ExpressionWrapper, F, OuterRef, Q, Subquery, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KT
from django.db.models.functions import Lower, TruncTime
from django.test.utils import register_lookup

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


class Entry(models.Model):
    title = models.TextField()
    payload = models.JSONField()
    labels = ArrayField(models.TextField())
    attributes = HStoreField()
    stamp = models.DateTimeField()

    class Meta:
        app_label = "iexact_parameters"


def compare(postgres, rows):
    stock = rows.query.clone().get_compiler(connection=postgres)
    native = rows.query.clone().get_compiler(connection=postgres)
    try:
        expected = stock.as_sql()
    except TypeError as error:
        with pytest.raises(TypeError) as actual:
            compile_statement(native)
        assert actual.value.args == error.args
    else:
        assert compile_statement(native) == expected
    assert postgres.connection is None


@pytest.mark.parametrize(
    "rhs",
    [
        F("labels__0"),
        F("attributes__name"),
        F("stamp__date"),
        TruncTime("stamp"),
        ExpressionWrapper(F("labels__0"), output_field=models.TextField()),
        RawSQL("%s", ("blue",)),
        RawSQL("%s", ["blue"]),
        RawSQL("NULL", ()),
        Lower(F("labels__0")),
        Unaccent(KT("payload__name")),
        SearchHeadline("title", "blue"),
        Case(default=F("labels__0")),
        Case(When(pk__in=[], then=Value("absent")), default=F("labels__0")),
        Case(When(~Q(pk__in=[]), then=F("labels__0")), default=Value("absent")),
        Case(When(pk=1, then=F("labels__0")), default=F("title")),
    ],
)
def test_iexact_expression_result(postgres, rhs):
    compare(postgres, Entry.objects.filter(title__iexact=rhs))


@pytest.mark.parametrize("rhs", [F("labels__0"), F("attributes__name")])
def test_iexact_json_and_hstore_keys(postgres, rhs):
    compare(postgres, Entry.objects.filter(payload__name__iexact=rhs))
    compare(postgres, Entry.objects.filter(attributes__name__iexact=rhs))


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("pk", [1, OuterRef("pk")])
def test_iexact_subquery_parameters(postgres, wrapped, pk):
    query = Entry.objects.filter(pk=pk).values("title")[:1]
    compare(postgres, Entry.objects.filter(title__iexact=Subquery(query) if wrapped else query))


def test_bilateral_iexact_uses_outer_function_parameters(postgres):
    with register_lookup(models.TextField, Unaccent):
        compare(postgres, Entry.objects.filter(title__unaccent__iexact=KT("payload__name")))


@pytest.mark.parametrize(
    "expression",
    [
        Case(default=KT("payload__name")),
        Case(When(pk__in=[], then=F("title")), default=F("labels__0")),
        Case(When(~Q(pk__in=[]), then=F("labels__0")), default=F("title")),
        Case(When(pk__in=[], then=F("title")), default=Value("blue", output_field=models.TextField())),
        ExpressionWrapper(Case(default=Case(default=F("labels__0"))), output_field=models.TextField()),
        Lower(Case(default=F("labels__0"))),
        Unaccent(KT("payload__name")),
        SearchHeadline("title", "blue"),
        F("attributes__keys"),
        F("labels__len"),
    ],
)
def test_selected_expression_keeps_its_parameter_container(postgres, expression):
    query = Entry.objects.values(result=expression).query
    stock = query.clone().get_compiler(connection=postgres)
    native = query.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    assert compile_statement(native) == expected
    assert native.select[0][1:] == stock.select[0][1:]
    assert postgres.connection is None
