"""Execute resolved PostgreSQL writes and check their effects through Django."""

from __future__ import annotations

import asyncio

import django
import pytest
from asgiref.sync import sync_to_async
from django.contrib.postgres.fields import ArrayField, IntegerRangeField
from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.backends.postgresql.psycopg_any import NumericRange
from django.db.models import F
from django.db.models.constants import OnConflict
from django.db.models.deletion import Collector
from django.db.models.sql import DeleteQuery, InsertQuery, UpdateQuery
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_native, _orm_resolved, async_orm
from django_bolt._orm_resolved import compile_statement
from tests.test_models import Tag
from tests.test_orm_resolved_writes import Record, insert

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_native_writes
from .test_loop_native import check

on_loop = pg.on_loop
related = test_loop_native_writes.related
pytestmark = pytest.mark.postgres


@pytest.fixture
def rendered(monkeypatch):
    rendered = []

    def traced(compiler, **kwargs):
        result = compile_statement(compiler, **kwargs)
        if result is not None and isinstance(compiler.query, (InsertQuery, UpdateQuery, DeleteQuery)):
            rendered.append((type(compiler.query), asyncio.get_running_loop()))
        return result

    monkeypatch.setattr(_orm_resolved, "compile_statement", traced)
    return rendered


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_resolved_write_effects(on_loop, monkeypatch):
    connection = connections[pg.ALIAS]
    with connection.schema_editor() as editor:
        editor.create_model(Record)
    monkeypatch.setattr(_orm_native, "enabled", True)
    records = Record.objects.using(pg.ALIAS).order_by("code")

    def execute(query, *returning):
        compiler = query.get_compiler(connection=connection)
        if returning:
            compiler.returning_fields = [Record._meta.get_field(name) for name in returning]
        statement = compile_statement(compiler)
        assert statement is not None
        if isinstance(statement, list):
            (statement,) = statement
        with connection.cursor() as cursor:
            cursor.execute(*statement)
            return cursor.fetchall() if returning else cursor.rowcount

    fields = ("code", "count", "parent", "changed")
    root = Record(code="root")
    (row,) = execute(insert(fields, [root]), "id", "count", "changed")
    root_id, count, changed = row
    assert count == 5
    assert changed == root.changed

    child = Record(code="child", count=2, parent_id=root_id)
    other = Record(code="other", count=7)
    assert execute(insert(fields, [child, other]), "code", "count") == [("child", 2), ("other", 7)]
    assert execute(insert(fields, [other], conflict=OnConflict.IGNORE), "id") == []
    other.count = 11
    assert execute(insert(fields, [other], conflict=OnConflict.UPDATE), "count") == [(11,)]

    children = records.filter(parent__code="root")
    update = children.query.chain(UpdateQuery)
    update.add_update_values({"count": F("count") + 4})
    if django.VERSION >= (6, 0):
        assert execute(update, "code", "count") == [("child", 6)]
    else:
        assert execute(update) == 1
    assert list(records.values_list("code", "count")) == [("child", 6), ("other", 11), ("root", 5)]

    with pytest.raises(EmptyResultSet):
        execute(records.filter(pk__in=[]).query.chain(DeleteQuery))
    assert execute(children.query.chain(DeleteQuery)) == 1
    assert list(records.values_list("code", "count")) == [("other", 11), ("root", 5)]


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_sync_helper_executes_native_writes_on_the_callers_loop(on_loop, rendered):
    api = BoltAPI()

    @sync_to_async
    def work():
        tags = Tag.objects.using(pg.ALIAS)
        obj = tags.create(name="inserted")
        assert obj.pk is not None
        subset = tags.filter(pk=obj.pk)
        assert subset.update(description="changed") == 1
        assert subset.get().description == "changed"
        assert subset._raw_delete(pg.ALIAS) == 1
        assert subset.update(description="gone") == 0
        assert pg._posts().filter(author__name="Ada").update(content="owner") == 2

    @api.get("/read")
    async def endpoint():
        await work()
        expected = [InsertQuery, UpdateQuery, DeleteQuery, UpdateQuery, UpdateQuery]
        assert rendered == [(kind, asyncio.get_running_loop()) for kind in expected]
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
    assert list(pg._posts().order_by("id").values_list("content", flat=True)) == ["owner", "owner", "text"]


def test_custom_collector_keeps_additional_matches(related, monkeypatch):
    node, edge, _ = related
    nodes = node.objects.using(pg.ALIAS)
    edges = edge.objects.using(pg.ALIAS)
    target = nodes.create(name="target")
    other = nodes.create(name="other")
    edges.create(left=target)
    extra = edges.create(left=other)
    untouched = edges.create(left=other)
    original = Collector.related_objects

    def with_extra_row(collector, related_model, related_fields, objs):
        children = original(collector, related_model, related_fields, objs)
        if related_model is edge:
            return children | edge.objects.using(pg.ALIAS).filter(pk=extra.pk)
        return children

    monkeypatch.setattr(Collector, "related_objects", with_extra_row)
    api = BoltAPI()

    @api.get("/read")
    async def endpoint():
        deleted = await target.adelete()
        assert deleted == (3, {node._meta.label: 1, edge._meta.label: 2})
        return {"ok": True}

    check(api)
    assert list(edges.all()) == [untouched]
    assert list(nodes.all()) == [other]


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_server_defaults_are_evaluated_once_per_inserted_row(on_loop, monkeypatch):
    calls = []

    def initial_name():
        calls.append(1)
        return f"row-{len(calls)}"

    with isolate_apps():

        class Sequenced(models.Model):
            name = models.CharField(max_length=30, default=initial_name)
            stamp = models.BigIntegerField(
                db_default=models.Func(
                    models.Value("write_sequence"), function="nextval", output_field=models.BigIntegerField()
                )
            )

            class Meta:
                app_label = "volatile_writes"

        connection = connections[pg.ALIAS]
        with connection.cursor() as cursor:
            cursor.execute("CREATE SEQUENCE write_sequence START 401")
        with connection.schema_editor() as editor:
            editor.create_model(Sequenced)
        monkeypatch.setattr(_orm_native, "enabled", True)
        fields = [Sequenced._meta.get_field(name) for name in ("name", "stamp")]

        def save(rows):
            query = InsertQuery(Sequenced)
            query.insert_values(fields, rows)
            compiler = query.get_compiler(connection=connection)
            compiler.returning_fields = fields
            ((sql, params),) = compile_statement(compiler)
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall()

        assert save([Sequenced(), Sequenced()]) == [("row-1", 401), ("row-2", 402)]
        assert save([Sequenced(), Sequenced(stamp=0), Sequenced()]) == [
            ("row-3", 403),
            ("row-4", 0),
            ("row-5", 404),
        ]
        assert len(calls) == 5
        with connection.cursor() as cursor:
            cursor.execute("SELECT last_value FROM write_sequence")
            assert cursor.fetchone() == (404,)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_array_and_range_writes_through_sync_helper(on_loop, rendered):
    with isolate_apps():

        class Grid(models.Model):
            numbers = ArrayField(models.IntegerField(), size=4, null=True)
            names = ArrayField(ArrayField(models.CharField(max_length=8)), null=True)
            period = IntegerRangeField(null=True)
            metadata = ArrayField(models.JSONField(), null=True)

            class Meta:
                app_label = "array_writes"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Grid)

        api = BoltAPI()

        @sync_to_async
        def work():
            rows = Grid.objects.using(pg.ALIAS)
            saved = rows.create(
                numbers=[3, 5], names=[["one", "two"]], period=NumericRange(1, 4), metadata=[{"a": "b"}]
            )
            assert saved.pk is not None
            subset = rows.filter(pk=saved.pk)
            assert subset.update(numbers=[6], names=F("names"), period=NumericRange(3, 9)) == 1
            saved = subset.get()
            assert saved.numbers == [6] and saved.names == [["one", "two"]]
            assert saved.period == NumericRange(3, 9) and saved.metadata == [{"a": "b"}]
            assert subset.update(numbers=None) == 1
            assert subset.get().numbers is None
            assert subset._raw_delete(pg.ALIAS) == 1

        @api.get("/read")
        async def endpoint():
            await work()
            expected = [InsertQuery, UpdateQuery, UpdateQuery, DeleteQuery]
            assert rendered == [(kind, asyncio.get_running_loop()) for kind in expected]
            return {"ok": True}

        try:
            with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
                check(api)
        finally:
            async_orm.configure()
