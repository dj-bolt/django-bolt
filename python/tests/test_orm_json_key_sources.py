"""PostgreSQL processes the RHS of a JSON key lookup before folding its path."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db.models import Case, F, OuterRef, Q, Subquery, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_json as json_queries

Document = json_queries.Document
postgres = json_queries.postgres


def source(shape):
    rows = Document.objects.values("other")
    empty = Subquery(rows.none()[:1])
    if shape == "empty":
        return empty
    if shape == "zero_limit":
        return Subquery(rows.filter(pk=OuterRef("pk"))[:0])
    if shape == "empty_case":
        return Case(When(pk__in=[], then=F("data")), default=empty)
    if shape == "live_case":
        return Case(When(label="discarded", then=F("data")), default=F("other"))
    if shape == "coalesce":
        return Coalesce(empty, F("data"))
    return Subquery(rows.filter(label="discarded", pk=OuterRef("pk"))[:1])


@pytest.mark.parametrize("shape", ["empty", "zero_limit", "empty_case", "live_case", "coalesce", "correlated"])
@pytest.mark.parametrize("branch", ["filter", "exclude", "or"])
def test_has_key_preserves_rhs_empty_results_and_discards_rhs_bindings(postgres, shape, branch):
    def compiler():
        rows = Document.objects.filter(label__gte="first")
        if branch == "filter":
            rows = rows.alias(obj=source(shape)).filter(data__has_key=F("obj__name"))
        elif branch == "exclude":
            rows = rows.exclude(data__has_key=KeyTransform("0", KeyTransform("path", source(shape))))
        else:
            rows = rows.filter(Q(data__has_key=KeyTextTransform("name", source(shape))) | Q(label="kept"))
        return rows.filter(label__lt="last").query.get_compiler(connection=postgres)

    # Django can fold the key path onto a shared lookup in place. Give each
    # compiler a fresh expression tree, including the RHS subquery.
    stock, native = compiler(), compiler()
    try:
        expected = stock.as_sql()
    except EmptyResultSet:
        with pytest.raises(EmptyResultSet):
            compile_statement(native)
    else:
        assert compile_statement(native) == expected
        assert "discarded" not in expected[1]
    assert postgres.connection is None


@pytest.mark.parametrize("lookup", ["has_keys", "has_any_keys"])
def test_plural_key_lookups_keep_djangos_prepared_key_list(postgres, lookup):
    keys = ["name", F("other__name"), KeyTransform("leaf", F("other")), Value("tag")]
    rows = Document.objects.filter(**{f"data__{lookup}": keys})
    expected = rows.query.clone().get_compiler(connection=postgres).as_sql()
    assert compile_statement(rows.query.get_compiler(connection=postgres)) == expected
