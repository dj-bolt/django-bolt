"""A subquery must validate row locks on the same connection as its parent."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import UpdateQuery
from django.db.transaction import TransactionManagementError

from django_bolt import _orm_resolved
from django_bolt._orm_eligibility import can_compile

from . import test_orm_resolved as resolved

entries = resolved.entries


def locked_query(entries, shape):
    inner = entries.order_by("pk").select_for_update(skip_locked=True, no_key=True, of=("self",))
    if shape == "exists":
        return entries.filter(models.Exists(inner.filter(pk=models.OuterRef("pk")))).query
    if shape == "scalar":
        return entries.annotate(first=models.Subquery(inner.values("number")[:1])).query
    selected = entries.filter(pk__in=inner.values("pk")[:2])
    if shape == "both":
        return selected.select_for_update(nowait=True).query
    if shape == "update":
        query = selected.query.chain(UpdateQuery)
        query.add_update_values({"number": 41})
        return query
    return selected.query


@pytest.mark.parametrize("shape", ["in", "exists", "scalar", "both", "update"])
@pytest.mark.parametrize("autocommit", [False, True])
def test_lock_validation_follows_the_connection(entries, shape, autocommit):
    db = DatabaseWrapper({"OPTIONS": {}})
    query = locked_query(entries, shape)
    compiler = query.get_compiler(connection=db)
    assert not can_compile(compiler)
    assert _orm_resolved.compile_statement(compiler) is None
    assert _orm_resolved.compile_statement(compiler, checked=True) is None
    assert db.connection is None
    db.get_autocommit = lambda: autocommit
    stock = query.clone().get_compiler(connection=db)
    if autocommit:
        with pytest.raises(TransactionManagementError) as expected:
            stock.as_sql()
        with pytest.raises(TransactionManagementError) as actual:
            _orm_resolved.compile_statement(compiler, leased=True)
        assert actual.value.args == expected.value.args
    else:
        sql, params = stock.as_sql()
        assert "FOR NO KEY UPDATE" in sql
        assert _orm_resolved.compile_statement(compiler, leased=True) == (sql, tuple(params))
    assert db.connection is None
