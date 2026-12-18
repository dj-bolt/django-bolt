"""A compiler constructed with django.db.connection follows the caller's local backend."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from django.db import connection, connections
from django.db.models import Subquery
from django.db.models.functions import JSONObject
from django.db.models.sql.constants import SINGLE
from django.utils.connection import ConnectionProxy

from django_bolt import _orm_intercept, _orm_postgres, _orm_resolved

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


def compiler():
    query = Subquery(Item.objects.filter(rank__gte=5).values("rank")[:1]).query
    return query.get_compiler(connection=connection)


def test_explicit_connection_retains_proxy_and_local_settings(postgres, monkeypatch):
    monkeypatch.setattr(connections._connections, "default", postgres, raising=False)
    expected = compiler().as_sql()
    candidate = compiler()
    assert _orm_resolved.compile_statement(candidate) == expected
    assert candidate.connection is connection
    assert candidate.using is None
    assert postgres.connection is None

    # Resolving a proxy once must not bypass future changes on the wrapper.
    monkeypatch.setattr(postgres.ops, "quote_name", lambda name: f'"custom {name}"')
    assert _orm_resolved.compile_statement(compiler()) is None


@pytest.mark.parametrize("worker", [False, True])
def test_explicit_connection_executes_on_the_current_wrapper(postgres, monkeypatch, worker):
    monkeypatch.setattr(connections._connections, "default", postgres, raising=False)
    expected = compiler().as_sql()
    cursor = Mock()
    cursor.fetchone.return_value = (7,)
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    compiled = []
    original = _orm_resolved.compile_statement

    def render(statement, **kwargs):
        result = original(statement, **kwargs)
        compiled.append(result)
        return result

    monkeypatch.setattr(_orm_resolved, "compile_statement", render)
    token = _orm_intercept._call.set(_orm_intercept._Call(None) if worker else None)
    try:
        query = compiler()
        assert _orm_intercept._intercept(_orm_intercept._execute_sql)(query, SINGLE) == (7,)
        assert query.connection is connection
    finally:
        _orm_intercept._call.reset(token)
    cursor.execute.assert_called_once_with(*expected)
    assert compiled == [expected]
    assert postgres.connection is None


def test_proxy_can_use_a_cached_version_and_a_detached_backend_stays_cold(postgres, monkeypatch):
    query = Item.objects.annotate(item=JSONObject(rank="rank")).values("item").query
    with monkeypatch.context() as local:
        local.setattr(connections._connections, "default", postgres, raising=False)
        expected = query.clone().get_compiler(connection=connection).as_sql()
        assert _orm_resolved.compile_statement(query.clone().get_compiler(connection=connection)) == expected

    del postgres.pg_version
    vars(postgres.features).pop("is_postgresql_16", None)
    candidate = query.clone().get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(candidate, owner=True) is None
    assert postgres.connection is None


def test_do_not_bind_a_changed_proxy(postgres, monkeypatch):
    monkeypatch.setattr(connections._connections, "default", postgres, raising=False)
    candidate = compiler()
    assert _orm_postgres.default_backend() is postgres
    with monkeypatch.context() as guard:
        guard.setattr(ConnectionProxy, "__getattr__", lambda *_: pytest.fail("unexpected proxy access"))
        assert _orm_resolved.compile_statement(candidate) is None
    with monkeypatch.context() as guard:
        guard.setitem(vars(connection), "features", object())
        assert _orm_resolved.compile_statement(candidate) is None
    assert _orm_postgres.default_backend() is postgres
