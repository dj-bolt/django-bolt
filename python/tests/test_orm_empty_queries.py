"""An empty predicate can finish before the pool opens a connection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.db import connections, models
from django.db.backends.postgresql.base import DatabaseWrapper

from django_bolt import _orm_native, async_orm

from .test_orm_differential import Item


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False])
async def test_empty_manager_needs_no_connection(monkeypatch, native):
    async def unexpected():
        raise AssertionError("Attempted to open a PostgreSQL connection for an empty queryset.")

    alias = "empty_manager"
    postgres = DatabaseWrapper({"OPTIONS": {}}, alias)
    pool = SimpleNamespace(alias=alias, pg_version=None, prepare=unexpected, select_cache=async_orm.SelectCache())
    database = async_orm._Database(pool, postgres)
    monkeypatch.setattr(_orm_native, "enabled", native)
    monkeypatch.setattr(async_orm, "_query_database", lambda _qs: database)
    connections[alias] = postgres
    try:
        empty = Item.objects.using(alias).none()
        assert await async_orm._acount(empty) == 0
        assert await async_orm._aexists(empty) is False
        assert await async_orm._aaggregate(empty, models.Count("uid"), total=models.Sum("rank", default=7)) == {
            "uid__count": 0,
            "total": 7,
        }
        assert postgres.connection is None
    finally:
        del connections[alias]


@pytest.mark.asyncio
@pytest.mark.parametrize("elide_empty", [True, False])
async def test_non_elided_statement_still_prepares_the_connection(monkeypatch, elide_empty):
    postgres = DatabaseWrapper({"OPTIONS": {}})
    pool = SimpleNamespace(pg_version=None, wrapped=False, select_cache=async_orm.SelectCache())

    async def prepare():
        pool.pg_version = 170000

    pool.prepare = prepare
    monkeypatch.setattr(_orm_native, "enabled", True)
    query = Item.objects.none().query
    if elide_empty:
        # A negated NothingNode matches all rows.
        query.where.negate()
    expected = query.clone().get_compiler(connection=postgres, elide_empty=elide_empty).as_sql()
    compiler = query.get_compiler(connection=postgres, elide_empty=elide_empty)
    assert await async_orm._compiled(pool, compiler) == expected
    assert pool.pg_version == 170000
    assert vars(postgres)["pg_version"] == pool.pg_version
