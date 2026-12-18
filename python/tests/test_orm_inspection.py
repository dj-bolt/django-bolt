"""Public Query SQL inspection must match Django without submitting statements."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.models.sql.query import Query
from django.db.transaction import TransactionManagementError

from django_bolt import _orm_native, _orm_nested, _orm_resolved

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


@pytest.fixture
def inspected(postgres, monkeypatch):
    compiled = []
    render = _orm_resolved.compile_statement

    def observe(compiler, **options):
        result = render(compiler, **options)
        if result is not None:
            compiled.append((compiler.using, compiler.connection, result))
        return result

    monkeypatch.setattr(connections._connections, "default", postgres, raising=False)
    monkeypatch.setattr(Query, "sql_with_params", _orm_nested.PARAMETERS[1])
    monkeypatch.setattr(_orm_resolved, "compile_statement", observe)
    return compiled


def _grouped():
    inner = Item.objects.filter(owner=models.OuterRef("pk"), label__contains="10%")
    return (
        Item.objects.using("other")
        .filter(models.Exists(inner), rank__gte=7)
        .values("label")
        .annotate(n=models.Count("pk"))
        .filter(n__gt=1)
        .order_by("-n")
    )


def _check_pair(postgres, compiled):
    expected = _orm_nested.PARAMETERS[0](_grouped().query)
    query = _grouped().query
    assert query.sql_with_params() == expected
    assert str(query) == expected[0] % expected[1]
    assert compiled == [("default", postgres, expected)] * 2
    assert [(type(value), repr(value)) for value in compiled[0][-1][1]] == [
        (type(value), repr(value)) for value in expected[1]
    ]
    # Compiling a Query cannot consume or duplicate its joins or expressions.
    assert query.clone().get_compiler("default").as_sql() == expected
    assert postgres.connection is None


def test_sql_with_params_uses_default_alias_without_dispatch(inspected, postgres):
    _check_pair(postgres, inspected)


@pytest.mark.asyncio
async def test_inspect_on_current_loop(inspected, postgres, monkeypatch):
    # Install and restore the async wrapper in the task that owns it.
    with monkeypatch.context() as scoped:
        scoped.setattr(connections._connections, "default", postgres, raising=False)
        _check_pair(postgres, inspected)


def test_inspection_keeps_empty_queries_and_autocommit_errors(postgres, inspected, monkeypatch):
    monkeypatch.setattr(postgres, "get_autocommit", lambda: True)
    with pytest.raises(EmptyResultSet):
        Item.objects.none().query.sql_with_params()
    with pytest.raises(TransactionManagementError, match="select_for_update"):
        Item.objects.select_for_update().query.sql_with_params()
    assert not inspected
    assert postgres.connection is None


def test_custom_aggregate_receives_original_inspection_context_once(postgres, inspected):
    seen = []

    class Total(models.Sum):
        def as_postgresql(self, compiler, connection):
            seen.append((compiler.query, compiler.using, connection))
            return super().as_sql(compiler, connection, function="sum")

    query = Item.objects.values("live").annotate(amount=Total("rank")).query
    sql, params = query.sql_with_params()
    assert "sum(" in sql
    assert seen == [(query, "default", postgres)]
    assert inspected == [("default", postgres, (sql, params))]
    assert postgres.connection is None


def test_replaced_compiler_factory_is_called_once(postgres, inspected, monkeypatch):
    query = Item.objects.all().query
    seen = []

    class Extension:
        def as_sql(self):
            seen.append("render")
            return "SELECT %s", (31,)

    def factory(using):
        seen.append(using)
        return Extension()

    monkeypatch.setattr(query, "get_compiler", factory)
    assert query.sql_with_params() == ("SELECT %s", (31,))
    assert seen == ["default", "render"]
    assert not inspected
    assert postgres.connection is None


def test_inspection_respects_native_setting(postgres, inspected, monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", False)
    query = _grouped().query
    assert query.sql_with_params() == _orm_nested.PARAMETERS[0](query.clone())
    assert not inspected
    assert postgres.connection is None
