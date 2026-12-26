"""Render public SQL inspection and subqueries embedded by worker hooks.

Django's Subquery and Exists call Query.as_sql() directly. This bypasses
both the outer compiler's compile() and the execute_sql() interception.
Only a nested query on the active hook's connection may use its compiler.
Public Query.sql_with_params() always uses the default database.
"""

from __future__ import annotations

from asyncio.events import _get_running_loop
from contextlib import contextmanager
from functools import wraps
from threading import local
from types import FunctionType

from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models.sql.query import Query

from ._orm_hooks import original

_stock = original(Query, "as_sql")
_params = original(Query, "sql_with_params")
_worker = local()


@wraps(_stock)
def _as_sql(self, compiler, connection):
    if (
        type(self) is Query
        and (scope := getattr(_worker, "scope", None)) is not None
        and scope.compilers.get(id(compiler)) is compiler
        and scope.connection is connection
        and _get_running_loop() is None
        and vars(self).get("subquery") is True
        and connection.features.ignores_unnecessary_order_by_in_subqueries is True
    ):
        result = scope.render(self, connection)
        if result is not None:
            sql, params = result
            return f"({sql})", params
    return _stock(self, compiler, connection)


@wraps(_params)
def _sql_with_params(self):
    # Application SQL functions sometimes embed this pair directly. The
    # public method always chooses the default alias, even when the parent
    # was routed elsewhere. Preserve that choice and the compiler's using.
    if type(self) is not Query:
        return _params(self)
    scope = getattr(_worker, "scope", None)
    if scope is None:
        from ._orm_intercept import inspect_query  # noqa: PLC0415 - the interceptor registers this hook

        return inspect_query(self)
    if _get_running_loop() is None and scope.connection is connections[DEFAULT_DB_ALIAS]:
        result = scope.render(self, scope.connection, using=DEFAULT_DB_ALIAS)
        if result is not None:
            return result
    return _params(self)


# Never take over a pre-existing application override. The class guards
# still reject any replacement installed after this module was loaded.
REPLACEMENT = (_stock, _as_sql) if type(_stock) is FunctionType else None
PARAMETERS = (_params, _sql_with_params) if type(_params) is FunctionType else None


class _Scope:
    __slots__ = ("compilers", "connection", "render")

    def __init__(self, compiler, render):
        self.connection = compiler.connection
        self.compilers = {id(compiler): compiler}
        self.render = render


def include(compiler):
    # A summary or an embedded predicate may have its own compiler.
    # Independent inspection on this connection must still go to Django.
    scope = getattr(_worker, "scope", None)
    if scope is not None and compiler.connection is scope.connection:
        scope.compilers[id(compiler)] = compiler


@contextmanager
def on_worker(compiler, render):
    previous = getattr(_worker, "scope", None)
    _worker.scope = _Scope(compiler, render)
    try:
        yield
    finally:
        _worker.scope = previous
