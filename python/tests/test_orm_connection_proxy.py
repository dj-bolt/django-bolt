"""A compiler constructed with django.db.connection follows the caller's local backend."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
from django.core.exceptions import SynchronousOnlyOperation
from django.db import connection, connections
from django.db.models import Subquery
from django.db.models.functions import JSONObject
from django.db.models.sql.constants import SINGLE
from django.utils.connection import ConnectionProxy

from django_bolt import _orm_intercept, _orm_postgres, _orm_resolved

from . import test_orm_resolved_functions as functions
from .orm_connections import local_connections
from .test_orm_differential import Item

postgres = functions.postgres


def compiler():
    query = Subquery(Item.objects.filter(rank__gte=5).values("rank")[:1]).query
    return query.get_compiler(connection=connection)


def test_scoped_backend_restores_the_existing_wrapper(postgres, monkeypatch):
    original = connections["default"]
    with monkeypatch.context() as scoped:
        scoped.setitem(local_connections, "default", postgres)
        assert connections["default"] is postgres
    assert connections["default"] is original


def test_explicit_connection_retains_proxy_and_local_settings(postgres, monkeypatch):
    monkeypatch.setitem(local_connections, "default", postgres)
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
    monkeypatch.setitem(local_connections, "default", postgres)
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
        local.setitem(local_connections, "default", postgres)
        expected = query.clone().get_compiler(connection=connection).as_sql()
        assert _orm_resolved.compile_statement(query.clone().get_compiler(connection=connection)) == expected

    del postgres.pg_version
    vars(postgres.features).pop("is_postgresql_16", None)
    candidate = query.clone().get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(candidate, owner=True) is None
    assert postgres.connection is None


def test_do_not_bind_a_changed_proxy(postgres, monkeypatch):
    monkeypatch.setitem(local_connections, "default", postgres)
    candidate = compiler()
    assert _orm_postgres.default_backend() is postgres
    with monkeypatch.context() as guard:
        guard.setattr(ConnectionProxy, "__getattr__", lambda *_: pytest.fail("unexpected proxy access"))
        assert _orm_resolved.compile_statement(candidate) is None
    with monkeypatch.context() as guard:
        guard.setitem(vars(connection), "features", object())
        assert _orm_resolved.compile_statement(candidate) is None
    assert _orm_postgres.default_backend() is postgres


@pytest.mark.asyncio
async def test_reentered_loop_compiles_sync_reads_but_preserves_django_async_safety(postgres, monkeypatch):
    # async_to_sync can carry the sync worker's context back onto its caller loop.
    compiled = []
    original = _orm_resolved.compile_statement

    def render(statement, **kwargs):
        result = original(statement, **kwargs)
        compiled.append((statement.connection, result))
        return result

    def unexpected(*args, **kwargs):
        pytest.fail("A synchronous read on an active loop must not dispatch SQL")

    with monkeypatch.context() as patch:
        patch.delenv("DJANGO_ALLOW_ASYNC_UNSAFE", raising=False)
        patch.setitem(local_connections, "default", postgres)
        patch.setattr(_orm_resolved, "compile_statement", render)
        patch.setattr(_orm_intercept, "_sync_dispatch", unexpected)
        patch.setattr(_orm_intercept, "_writes", True)
        execute = _orm_intercept._intercept(_orm_intercept._execute_sql)
        patch.setattr(postgres.ops.compiler("SQLCompiler"), "execute_sql", execute)
        expected = Item.objects.filter(pk=7).query.get_compiler(connection=postgres).as_sql()
        token = _orm_intercept._call.set(_orm_intercept._Call(asyncio.get_running_loop()))
        try:
            with pytest.raises(SynchronousOnlyOperation):
                list(Item.objects.filter(pk=7))
            with pytest.raises(SynchronousOnlyOperation):
                Item.objects.filter(pk=7).update(rank=2)
        finally:
            _orm_intercept._call.reset(token)
    assert compiled == [(postgres, expected)]
    assert postgres.connection is None
