"""Compare explicit subqueries for composite primary and related keys."""

from __future__ import annotations

import django
import pytest
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Subquery
from django.db.models.expressions import OutputFieldIsNoneError

from django_bolt import _orm_native

from .test_orm_resolved_lookups import Region, Town, differential


@pytest.mark.parametrize("row_comparisons", [False, True])
@pytest.mark.parametrize(("model", "field"), [(Region, "pk"), (Town, "region")])
@pytest.mark.parametrize("projection", [("pk",), ("number", "country")])
def test_explicit_subquery_membership(monkeypatch, row_comparisons, model, field, projection):
    monkeypatch.setattr(_orm_native, "enabled", True)
    postgres = DatabaseWrapper({"OPTIONS": {}})
    postgres.features.supports_tuple_lookups = row_comparisons
    inner = Region.objects.filter(number__gte=2).order_by("number").values(*projection)[:3]
    predicate = {f"{field}__in": Subquery(inner)}
    for operation in (model.objects.filter, model.objects.exclude):
        if django.VERSION >= (6, 0) and len(projection) > 1:
            # Django resolves Subquery.output_field during construction
            # and needs one composite field for a multi-column projection.
            with pytest.raises(OutputFieldIsNoneError, match="unknown output_field"):
                operation(**predicate)
        else:
            differential(operation(**predicate).query, postgres)
    assert postgres.connection is None
