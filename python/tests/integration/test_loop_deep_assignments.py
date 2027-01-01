"""Deep stock expressions use the same assignment and validation rules as shallow ones."""

from __future__ import annotations

import pytest
from django.db import connections, models
from django.db.models import F, Subquery, Value
from django.db.models.functions import Lower
from django.db.models.sql import InsertQuery, UpdateQuery

from django_bolt import BoltAPI, _orm_native, async_orm
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_writes
from .test_loop_native import check

on_loop = pg.on_loop
record = test_loop_native_writes.record
pytestmark = pytest.mark.postgres


def increments(value):
    for amount in range(1, 65):
        value = value + amount
    return value


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_deep_assignments_preserve_shared_subqueries_and_bound_values(record):
    rows = record.objects.using(pg.ALIAS)
    owner = rows.create(label="source", count=7)
    api = BoltAPI()

    def values():
        label = Value("DEEP")
        for _ in range(48):
            label = Lower(label)
        source = rows.filter(pk=owner.pk).values("count")[:1]
        shared = models.ExpressionWrapper(Subquery(source) + 3, output_field=models.IntegerField())
        return label, increments(shared) - shared, source

    label, count, _ = values()
    control = rows.create(label=label, count=count)
    expected = rows.values_list("label", "count").get(pk=control.pk)
    control.delete()

    @api.get("/read")
    async def read():
        label, count, source = values()
        query = source.query
        aliases = query.alias_refcount.copy()
        async with async_orm.atomic(pg.ALIAS):
            created = await rows.acreate(label=label, count=count)
            assert await rows.values_list("label", "count").aget(pk=created.pk) == expected
            assert await rows.filter(pk=created.pk).aupdate(count=increments(F("count"))) == 1
            assert (await rows.aget(pk=created.pk)).count == expected[1] + sum(range(1, 65))
        assert source.query is query and query.alias_refcount == aliases
        assert source._result_cache is None
        return {"ok": True}

    check(api)


def test_deep_unresolved_parent_assignment(record, monkeypatch):
    connection = connections[pg.ALIAS]
    obj = record.objects.using(pg.ALIAS).create(label="parent", count=4)
    monkeypatch.setattr(_orm_native, "enabled", True)

    def compiler():
        # Django leaves parent assignments unresolved until SQL generation.
        query = UpdateQuery(record)
        query.add_related_update(record, record._meta.get_field("count"), increments(F("count")))
        (parent,) = query.get_related_updates()
        parent.add_filter("pk", obj.pk)
        return parent.get_compiler(connection=connection)

    statement = compile_statement(compiler())
    assert statement == compiler().as_sql()
    with connection.cursor() as cursor:
        cursor.execute(*statement)
        assert cursor.rowcount == 1
    obj.refresh_from_db()
    assert obj.count == 4 + sum(range(1, 65))


def test_cyclic_assignment_declines_before_pre_save(record, monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    loop = Value(1) + 2
    loop.lhs = loop
    obj = record(label="cycle", count=loop)
    query = InsertQuery(record)
    query.insert_values([record._meta.get_field(name) for name in ("timestamp", "count")], [obj])
    assert compile_statement(query.get_compiler(using=pg.ALIAS)) is None
    assert obj.timestamp is None
