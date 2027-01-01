"""Lazy PostgreSQL feature detection follows the same owner as the query."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from threading import get_ident

import pytest
from django.db import connections
from django.db.backends.signals import connection_created
from django.db.models.functions import JSONObject

from django_bolt import _orm_intercept, _orm_resolved, async_orm
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.integration.test_loop_nested_locks import compiled_natively
from tests.test_models import BlogPost

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True),
]


@contextmanager
def cold_backend(db):
    db.close()
    vars(db).pop("pg_version", None)
    vars(db.features).pop("is_postgresql_16", None)
    opened = []

    def observe(connection, **kwargs):
        if connection is db:
            opened.append(get_ident())

    connection_created.connect(observe)
    try:
        yield opened
    finally:
        connection_created.disconnect(observe)


def test_version_dependent_sql_opens_the_same_temporary_connection_as_django(on_loop):
    async_orm.configure()
    db = connections[pg.ALIAS]
    posts = BlogPost.objects.using(pg.ALIAS)
    query = posts.annotate(item=JSONObject(title="title")).values_list("item", flat=True)

    def compiler():
        return query.query.clone().get_compiler(connection=db)

    with cold_backend(db) as expected_opened:
        expected = compiler().as_sql()
        assert db.connection is None
        expected_version = vars(db)["pg_version"]

    with cold_backend(db) as opened, compiled_natively():
        assert _orm_resolved.compile_statement(compiler()) is None

        async def borrowed():
            assert _orm_resolved.compile_statement(compiler(), owner=True) is None

        asyncio.run(borrowed())
        assert "pg_version" not in vars(db)
        assert opened == []
        # An ordinary SELECT has no version dependency.
        simple = posts.values("title").query.get_compiler(connection=db)
        assert _orm_intercept._Execution(simple, False, local=True).as_sql()
        assert opened == []
        assert _orm_intercept._Execution(compiler(), False, local=True).as_sql() == expected
        assert opened == expected_opened == [get_ident()]
        assert vars(db)["pg_version"] == expected_version
        assert db.connection is None
        assert _orm_intercept._Execution(compiler(), False, local=True).as_sql() == expected
        assert opened == [get_ident()]
        assert list(query.filter(title="Loops")) == [{"title": "Loops"}]
        assert opened == [get_ident(), get_ident()]
