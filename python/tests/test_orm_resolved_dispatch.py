"""Validate each query on a shared table and keep row locks on the owner."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.transaction import TransactionManagementError

from django_bolt._orm_eligibility import can_compile, safe_value
from django_bolt._orm_intercept import _Execution
from django_bolt._orm_resolved import compile_statement

from . import test_orm_nested_locks as locks
from .test_orm_eligibility import CustomModel

entries = locks.entries


@pytest.mark.parametrize("shape", ["in", "exists", "scalar", "both", "update"])
@pytest.mark.parametrize("autocommit", [False, True])
def test_nested_locks_use_owning_connection(entries, shape, autocommit):
    db = DatabaseWrapper({"OPTIONS": {}})
    db.get_autocommit = lambda: autocommit
    query = locks.locked_query(entries, shape)
    stock = query.clone().get_compiler(connection=db)
    bridged = _Execution(query.get_compiler(connection=db), shape == "update")
    if autocommit:
        with pytest.raises(TransactionManagementError) as expected:
            stock.as_sql()
        with pytest.raises(TransactionManagementError) as actual:
            bridged.as_sql()
        assert actual.value.args == expected.value.args
    else:
        sql, params = stock.as_sql()
        assert "FOR NO KEY UPDATE" in sql
        assert bridged.as_sql() == (sql, tuple(params))
    assert db.connection is None
    assert not db.execute_wrappers


def test_lock_does_not_authorize_a_later_application_expression(entries):
    calls = []

    class Absolute(models.Func):
        function = "ABS"

        def as_sql(self, compiler, connection, **kwargs):
            calls.append(connection)
            return super().as_sql(compiler, connection, **kwargs)

    db = DatabaseWrapper({"OPTIONS": {}})
    db.get_autocommit = lambda: False
    query = entries.select_for_update().annotate(magnitude=Absolute("number")).query
    expected = query.clone().get_compiler(connection=db).as_sql()
    calls.clear()
    compiler = query.get_compiler(connection=db)
    assert not can_compile(compiler, leased=True)
    assert not calls
    assert _Execution(compiler, False).as_sql() == expected
    assert calls == [db]
    assert db.connection is None
    assert not db.execute_wrappers


@pytest.mark.parametrize("branch", [0, 1])
def test_compound_queries_recheck_every_branch_and_live_model(entries, branch, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("The eligibility walk called an application hook")

    db = DatabaseWrapper({"OPTIONS": {}})
    query = entries.filter(number=1).union(entries.filter(number=2)).query
    expected = query.clone().get_compiler(connection=db).as_sql()
    assert compile_statement(query.get_compiler(connection=db)) == expected
    child = query.combined_queries[branch]
    with monkeypatch.context() as patch:
        patch.setattr(child, "get_select_mask", unexpected)
        assert compile_statement(query.get_compiler(connection=db)) is None
    with monkeypatch.context() as patch:
        patch.setattr(child.where.children[0], "as_postgresql", unexpected, raising=False)
        assert compile_statement(query.get_compiler(connection=db)) is None
    field = entries.model._meta.get_field("number")
    with monkeypatch.context() as patch:
        patch.setattr(field, "get_col", unexpected)
        assert compile_statement(query.get_compiler(connection=db)) is None
    assert compile_statement(query.get_compiler(connection=db)) == expected
    assert db.connection is None


def test_projected_column_permission_stays_with_its_query():
    projected = CustomModel.objects.values("pk").query
    full = CustomModel.objects.all().query
    assert safe_value(projected)
    assert not safe_value(full)
    assert not safe_value((full, projected))
    assert not safe_value((projected, full))
