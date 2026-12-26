"""A transaction worker can use its own open PostgreSQL connection for version checks."""

from __future__ import annotations

import asyncio

import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.db import connections, transaction
from django.db.models import OuterRef
from django.db.models.functions import JSONObject

from django_bolt import _orm_native, _orm_resolved
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.test_models import BlogPost

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True),
]


def test_json_array_uses_only_the_owning_workers_open_connection(on_loop, monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    posts = BlogPost.objects.using(pg.ALIAS)
    others = posts.filter(author=OuterRef("author")).exclude(pk=OuterRef("pk")).order_by("title")
    items = others.values(item=JSONObject(title="title"))
    query = posts.filter(title="Loops").annotate(related=ArraySubquery(items)).values_list("related", flat=True)
    connection = connections[pg.ALIAS]

    def compiler():
        return query.query.clone().get_compiler(connection=connection)

    async def on_borrowed_loop():
        assert _orm_resolved.compile_statement(compiler()) is None

    with transaction.atomic(using=pg.ALIAS):
        raw = connection.connection
        vars(connection).pop("pg_version", None)
        vars(connection.features).pop("is_postgresql_16", None)
        asyncio.run(on_borrowed_loop())
        assert "pg_version" not in vars(connection)
        actual = _orm_resolved.compile_statement(compiler())
        assert actual == compiler().as_sql()
        assert connection.connection is raw
        assert list(query) == [[{"title": "Lanes"}]]
