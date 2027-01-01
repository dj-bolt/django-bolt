"""SQL inspection for insert queries without objects, including Django regression #14019."""

from __future__ import annotations

import pytest
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery

from . import test_orm_resolved_writes as writes

postgres = writes.postgres


@pytest.mark.parametrize("names", [(), ("id",), ("count",), ("code", "count"), ("count", "code")])
@pytest.mark.parametrize("returning", [(), ("id",)])
@pytest.mark.parametrize("conflict", [None, OnConflict.IGNORE])
def test_empty_insert_keeps_django_columns_and_returning_params(postgres, names, returning, conflict):
    query = InsertQuery(writes.Record, on_conflict=conflict)
    fields = [writes.Record._meta.get_field(name) for name in names]
    query.insert_values(fields, [], raw=False)
    writes.compare(query, postgres, returning)
    assert query.fields == fields
    assert query.objs == []
