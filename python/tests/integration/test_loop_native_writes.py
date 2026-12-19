"""Observe the compiler and actual PostgreSQL writes on the serving thread."""

from __future__ import annotations

import asyncio
import sys
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from threading import get_ident
from types import ModuleType
from uuid import UUID

import pytest
from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import IntegrityError, NotSupportedError, connections, models
from django.db.backends.postgresql import compiler as pg_compiler
from django.db.backends.postgresql.compiler import SQLDeleteCompiler, SQLInsertCompiler, SQLUpdateCompiler
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models import F, Q
from django.db.models.deletion import Collector
from django.db.models.lookups import In, IntegerFieldExact
from django.db.models.sql.query import Query
from django.test import override_settings
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI, _orm_native_writes, _orm_resolved, _orm_transaction, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def record(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), isolate_apps():

        class Record(models.Model):
            label = models.CharField(max_length=50, unique=True, db_column="entry name")
            count = models.IntegerField(default=0, db_column="counter")
            price = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
            owner = models.ForeignKey("self", on_delete=models.DO_NOTHING, null=True, related_name="+")
            active = models.BooleanField(null=True)
            token = models.UUIDField(null=True)
            timestamp = models.DateTimeField(auto_now_add=True)

            class Meta:
                app_label = "native_writes"
                db_table = "test entries"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Record)
        yield Record
    async_orm.configure()


@contextmanager
def observe(*, write_checks=None, resolved_on=None):
    compilers = {cls.as_sql.__code__: cls.__name__ for cls in (SQLInsertCompiler, SQLUpdateCompiler, SQLDeleteCompiler)}
    counts = Counter()
    statements = []

    def trace(frame, event, arg):
        if (
            write_checks is not None
            and event == "c_call"
            and frame.f_globals is vars(_orm_native_writes)
            and arg.__name__ == "unchanged"
        ):
            write_checks.append(arg.__self__)
        if event == "return" and frame.f_code is _orm_resolved.compile_statement.__code__ and arg is not None:
            # Count successful compilations of a materialized write query
            # through either backend. Pending native writes skip both.
            cls = type(frame.f_locals["compiler"])
            if cls in (SQLInsertCompiler, SQLUpdateCompiler, SQLDeleteCompiler):
                counts[cls.__name__] += 1
                if resolved_on is not None:
                    resolved_on.append((cls.__name__, get_ident()))
        if event != "call":
            return
        code = frame.f_code
        if code in compilers:
            counts[compilers[code]] += 1
        elif code is Query.__init__.__code__:
            counts["Query"] += 1
        # Sentry can wrap execute() with a variadic function. Django binds sql and params here.
        elif code is CursorWrapper._execute.__code__:
            sql = frame.f_locals["sql"]
            if isinstance(sql, str) and sql.startswith(("INSERT", "UPDATE", "DELETE")):
                statements.append((sql, frame.f_locals["params"]))

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        yield counts, statements
    finally:
        sys.setprofile(previous)


def run(api):
    with TestClient(api) as client:
        response = client.get("/write")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_create_save_and_filtered_updates(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with observe() as (counts, statements):
            owner = await rows.acreate(label="a")
            obj = await rows.acreate(label="b'%s", owner=owner, active=True)
            assert obj.pk and obj.timestamp and obj._state.db == pg.ALIAS and not obj._state.adding
            obj.count = 3
            await obj.asave(update_fields=["count"])
            target = rows.filter(Q(active=True) | Q(pk=owner.pk)).exclude(owner_id=None)
            assert await target.aupdate(count=F("count") + 5, active=None) == 1
            assert await rows.filter(pk__in=[]).aupdate(count=100) == 0
            assert await rows.aupdate() == 0
        assert [s.split()[0] for s, _ in statements] == ["INSERT", "INSERT", "UPDATE", "UPDATE"]
        assert "b'%s" not in statements[1][0] and "b'%s" in statements[1][1]
        assert not counts, counts
        assert await rows.values_list("count", "active").aget(pk=obj.pk) == (8, None)
        assert (await rows.aget(pk=owner.pk)).count == 0
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_bulk_insert_update_and_conflicts(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with observe() as (counts, statements):
            objs = await rows.abulk_create([record(label="a"), record(label="b"), record(label="c", pk=99)])
            assert objs[2].pk == 99
            assert all(o.pk and o.timestamp and not o._state.adding for o in objs)
            objs[0].count = 5
            objs[0].token = UUID(int=25)
            objs[1].count = 9
            objs[1].price = Decimal("1.25")
            objs[2].count = 8
            changed = await rows.exclude(label="c").abulk_update(
                [*objs[:2], record(pk=objs[0].pk, count=300), objs[2]], ["count", "token", "price"], batch_size=3
            )
            assert changed == 2
            await rows.abulk_create(
                [record(label="b", count=4), record(label="d", count=2)],
                update_conflicts=True,
                unique_fields=["label"],
                update_fields=["count"],
            )
            await rows.abulk_create([record(label="b")], ignore_conflicts=True)
        assert [s.split()[0] for s, _ in statements] == ["INSERT", "INSERT", "UPDATE", "UPDATE", "INSERT", "INSERT"]
        assert "UNNEST" in statements[1][0] and "RETURNING" in statements[1][0]
        assert "ON CONFLICT" in statements[-2][0] and "DO NOTHING" in statements[-1][0]
        assert not counts, counts
        assert [v async for v in rows.order_by("label").values_list("count", flat=True)] == [5, 4, 0, 2]
        assert (await rows.aget(label="a")).token == UUID(int=25)
        assert (await rows.aget(label="b")).price == Decimal("1.25")
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_fast_delete_preserves_cache_count_and_rollback(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        a, b, c = await rows.abulk_create([record(label=s) for s in "abc"])
        selected = rows.filter(label__in=["a", "c"]).exclude(pk=c.pk)
        assert [x async for x in selected] == [a]
        with observe() as (counts, statements):
            assert await selected.adelete() == (1, {record._meta.label: 1})
            assert selected._result_cache is None
            assert await rows.filter(pk__in=[]).adelete() == (0, {})
            assert await b.adelete() == (1, {record._meta.label: 1})
        assert b.pk is None
        assert [s.split()[0] for s, _ in statements] == ["DELETE", "DELETE"]
        assert not counts, counts
        assert [x async for x in rows] == [c]
        with pytest.raises(IntegrityError):
            async with async_orm.atomic(pg.ALIAS):
                assert (await rows.adelete())[0] == 1
                await rows.abulk_create([record(label="dup"), record(label="dup")], batch_size=1)
        assert [x async for x in rows] == [c]
        return {"ok": True}

    run(api)


def test_native_disabled_and_django_validation(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with observe() as (counts, _):
            obj = await rows.acreate(label="a")
            assert await rows.filter(pk=obj.pk).aupdate(count=2) == 1
            assert (await rows.adelete())[0] == 1
        for name in ("SQLInsertCompiler", "SQLUpdateCompiler", "SQLDeleteCompiler"):
            assert counts[name] == 1
        with pytest.raises(FieldDoesNotExist):
            await rows.aupdate(unknown=1)
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_NATIVE=False):
        run(api)


def test_reused_writer_keeps_routing_hints_across_native_configuration(record):
    calls = []
    stored = []
    hint = object()

    class Router:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            calls.append((get_ident(), hints))
            return pg.ALIAS

    api = BoltAPI()

    @api.get("/write")
    async def write():
        assert record.objects.all().db == "default"
        calls.clear()
        if not stored:
            rows = record.objects.db_manager(hints={"marker": hint}).all()
            await rows.acreate(label="a")
            stored.append(rows)
            native = True
        else:
            rows = stored[0]
            native = False
        resolved = []
        with observe(resolved_on=resolved) as (counts, statements):
            selected = rows.filter(label="a")
            assert selected._for_write
            assert await selected.aupdate(count=F("count") + 1) == 1
        with observe() as (read_counts, extra_writes):
            assert (await selected.aget()).count == (1 if native else 2)
        assert len(statements) == 1 and not extra_writes
        assert calls and all(call == (get_ident(), {"marker": hint}) for call in calls)
        if native:
            # Django resolves the assignment before routing. Rust compiles
            # that private query once, on this loop.
            assert counts == {"Query": 1, "SQLUpdateCompiler": 1}
            # The subsequent get() takes its own private copy before calling the router.
            assert read_counts == {"Query": 1}
            assert resolved == [("SQLUpdateCompiler", get_ident())]
        else:
            assert counts["SQLUpdateCompiler"] == 1
            assert not resolved
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)
        with override_settings(BOLT_ASYNC_ORM_NATIVE=False):
            run(api)


def test_write_validation_precedes_value_preparation(record):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with observe() as (_, statements), pytest.raises(FieldDoesNotExist):
            await rows.aupdate(count="not-an-integer", missing=1)
        assert statements == []
        with observe() as (_, statements), pytest.raises(FieldError):
            await rows.aupdate(count="not-an-integer", price=F("missing") + 1)
        assert statements == []
        with observe() as (_, statements), pytest.raises(FieldError):
            await rows.abulk_update([record(pk=1, count="bad"), record(pk=2, count=F("missing"))], ["count"])
        assert statements == []
        return {"ok": True}

    run(api)


def test_duplicate_case_keys_custom_lookup_and_expressions(record):
    class MatchNone(In):
        def as_sql(self, compiler, connection):
            return "FALSE", ()

    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        first, second = await rows.abulk_create([record(label=s) for s in "ab"])
        first.count = 2
        second.count = F("count") + 7
        duplicate = record(pk=first.pk, count=11)
        with observe() as (counts, statements):
            assert await rows.abulk_update([first, second, duplicate], ["count"]) == 2
        assert not counts, counts
        [(sql, params)] = statements
        assert sql.count(" WHEN ") == 3 and " IN (%s, %s)" in sql
        assert tuple(params) == (first.pk, 2, second.pk, 7, first.pk, 11, first.pk, second.pk)
        first.count = 3
        with register_lookup(record._meta.pk, MatchNone):
            with observe() as (counts, statements):
                assert await rows.abulk_update([first], ["count"]) == 0
            assert counts["SQLUpdateCompiler"] == 1 and "FALSE" in statements[0][0]
        assert [v async for v in rows.order_by("label").values_list("count", flat=True)] == [2, 7]
        return {"ok": True}

    run(api)


def test_check_shared_write_hooks_once_and_notice_late_changes(record, monkeypatch):
    api = BoltAPI()
    original = models.IntegerField.get_db_prep_save
    calls = []
    owners = []

    def prepare(field, value, connection):
        calls.append(field.name)
        owners.append(get_ident())
        return original(field, value + 1, connection)

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="owner")
        row = rows.filter(pk=obj.pk)
        # The primary key and the target of the self-reference share a field class.
        checks = []
        with observe(write_checks=checks) as (counts, statements):
            assert await row.aupdate(count=3) == 1
        assert not counts and len(statements) == 1
        assert checks
        assert len(checks) == len(set(checks))

        with monkeypatch.context() as patch:
            patch.setattr(models.IntegerField, "get_db_prep_save", prepare)
            with observe() as (_, statements), trace_compilation() as compilers:
                assert await row.aupdate(count=4) == 1
            counts = Counter(name for name, _ in compilers)
            assert counts["SQLUpdateCompiler"] == 1 and len(statements) == 1
        assert calls == ["count"]
        assert owners == [thread for name, thread in compilers if name == "SQLUpdateCompiler"]
        assert owners[0] != get_ident()
        assert (await row.aget()).count == 5
        with observe() as (counts, statements):
            assert await row.aupdate(count=6) == 1
        assert not counts and len(statements) == 1
        assert (await row.aget()).count == 6
        return {"ok": True}

    run(api)


def test_django_compiler_and_field_hooks_still_run_once(record, monkeypatch):
    api = BoltAPI()
    field = record._meta.get_field("label")
    original = field.get_db_prep_save
    calls = []
    owners = []

    def prepare(value, connection):
        calls.append(value)
        owners.append(get_ident())
        return original(value.upper(), connection)

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="a")
        with monkeypatch.context() as patch:
            patch.setattr(field, "get_db_prep_save", prepare)
            with trace_compilation() as compilers:
                await rows.abulk_create([record(label="b")])
                await rows.filter(pk=obj.pk).aupdate(label="c")
            counts = Counter(name for name, _ in compilers)
            assert counts["SQLInsertCompiler"] == 1
            assert counts["SQLUpdateCompiler"] == 1
        assert calls == ["b", "c"]
        assert owners == [thread for name, thread in compilers if name in ("SQLInsertCompiler", "SQLUpdateCompiler")]
        assert all(thread != get_ident() for thread in owners)
        assert [v async for v in rows.order_by("label").values_list("label", flat=True)] == ["B", "C"]
        original_sql = SQLDeleteCompiler.as_sql

        def added_condition(compiler):
            sql, params = original_sql(compiler)
            return f"{sql} AND FALSE", params

        with monkeypatch.context() as patch:
            patch.setattr(SQLDeleteCompiler, "as_sql", added_condition)
            assert await rows.filter(pk=obj.pk).adelete() == (0, {})
        assert await rows.filter(pk=obj.pk).aexists()
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("bulk", [False, True])
def test_converter_installed_while_awaiting_insert(record, monkeypatch, bulk):
    api = BoltAPI()
    inserted = []
    converted = []

    def convert(value, expression, connection):
        converted.append(value)
        return value

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with monkeypatch.context() as patch:

            def watch(frame, event, arg):
                if event == "call" and frame.f_code is CursorWrapper._execute.__code__:
                    sql = frame.f_locals["sql"]
                    if isinstance(sql, str) and sql.startswith("INSERT"):
                        inserted.append(sql)
                        patch.setattr(record._meta.pk, "get_db_converters", lambda _connection: [convert])

            previous = sys.getprofile()
            sys.setprofile(watch)
            try:
                if bulk:
                    objs = await rows.abulk_create([record(label=s) for s in "ab"])
                else:
                    objs = [await rows.acreate(label="a")]
            finally:
                sys.setprofile(previous)
        assert len(inserted) == 1
        assert converted == [o.pk for o in objs]
        return {"ok": True}

    run(api)


@pytest.fixture
def related(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), isolate_apps("tests"):

        class Node(models.Model):
            key = models.AutoField(primary_key=True, db_column="node key")
            name = models.CharField(max_length=24)

            class Meta:
                app_label = "tests"

        class Edge(models.Model):
            left = models.ForeignKey(Node, models.CASCADE, related_name="+", db_column="left")
            right = models.ForeignKey(Node, models.CASCADE, related_name="+", null=True, db_column="right")

            class Meta:
                app_label = "tests"

        class Bucket(models.Model):
            nodes = models.ManyToManyField(Node)

            class Meta:
                app_label = "tests"

        with connections[pg.ALIAS].schema_editor() as editor:
            for model in (Node, Edge, Bucket):
                editor.create_model(model)
        yield Node, Edge, Bucket
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("instance", [False, True])
def test_cascade_compiles_collector_keys_and_preserves_dependencies(related, instance):
    node, edge, bucket = related
    api = BoltAPI()

    @api.get("/write")
    async def write():
        nodes = node.objects.using(pg.ALIAS)
        edges = edge.objects.using(pg.ALIAS)
        links = bucket.nodes.through.objects.using(pg.ALIAS)
        count = 1 if instance else 105
        items = await nodes.abulk_create([node(name=str(i)) for i in range(count)])
        keys = sorted((item.pk for item in items), reverse=True)
        first = items[0]
        other = await nodes.acreate(name="keep")
        group = await bucket.objects.using(pg.ALIAS).acreate()
        await links.abulk_create([links.model(bucket_id=group.pk, node_id=item.pk) for item in (first, other)])
        await edges.abulk_create(
            [
                edge(left=first),
                edge(left=other, right=first),
                edge(left=first, right=first),
                edge(left=other),
            ]
        )
        target = first if instance else nodes.exclude(pk=other.pk)
        with observe() as (calls, statements):
            assert await target.adelete() == (
                count + 4,
                {node._meta.label: count, edge._meta.label: 3, links.model._meta.label: 1},
            )
        assert len(statements) == (3 if instance else 4)
        assert calls["SQLDeleteCompiler"] == 0, calls
        children, parents = statements[:2], statements[2:]
        assert any(" OR " in sql and '"left"' in sql and '"right"' in sql for sql, _ in children)
        assert all('."node key" IN (' in sql for sql, _ in parents)
        assert [list(values) for _, values in parents] == [keys[i : i + 100] for i in range(0, len(keys), 100)]
        assert (first.pk is None) == instance
        assert [obj async for obj in nodes.all()] == [other]
        assert await edges.acount() == await links.acount() == 1
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("native", [True, False])
def test_cascade_keeps_extra_collector_conditions(related, monkeypatch, native):
    node, edge, _ = related
    original = Collector.related_objects
    api = BoltAPI()

    def scoped(collector, related_model, related_fields, objs):
        children = original(collector, related_model, related_fields, objs)
        if related_model is edge:
            return children.exclude(pk=999999)
        return children

    @api.get("/write")
    async def write():
        obj = await node.objects.using(pg.ALIAS).acreate(name="a")
        await edge.objects.using(pg.ALIAS).acreate(left_id=obj.pk)
        with observe() as (calls, statements):
            assert (await obj.adelete())[0] == 2
        assert calls["SQLDeleteCompiler"] == (1 if native else 3)
        assert len(statements) == 3
        assert any("NOT" in sql and 999999 in args for sql, args in statements)
        return {"ok": True}

    monkeypatch.setattr(Collector, "related_objects", scoped)
    with override_settings(BOLT_ASYNC_ORM_NATIVE=native):
        run(api)


def test_cascade_does_not_skip_set_null(related):
    node, _, _ = related

    class Reference(models.Model):
        target = models.ForeignKey(node, models.SET_NULL, null=True)

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Reference)

    api = BoltAPI()

    @api.get("/write")
    async def write():
        obj = await node.objects.using(pg.ALIAS).acreate(name="a")
        refs = Reference.objects.using(pg.ALIAS)
        ref = await refs.acreate(target_id=obj.pk)
        async with async_orm.atomic(pg.ALIAS):
            with pytest.raises(NotSupportedError, match="fall back"):
                await obj.adelete()
            assert (await refs.aget(pk=ref.pk)).target_id == obj.pk
        assert (await obj.adelete())[0] == 1
        assert obj.pk is None and (await refs.aget(pk=ref.pk)).target_id is None
        return {"ok": True}

    run(api)


def test_cancelled_cascade_rolls_back_child_without_replay(related):
    node, edge, _ = related
    api = BoltAPI()

    @api.get("/write")
    async def write():
        nodes = node.objects.using(pg.ALIAS)
        edges = edge.objects.using(pg.ALIAS)
        obj = await nodes.acreate(name="a")
        link = await edges.acreate(left_id=obj.pk)
        sent = []

        def cancel_after_child(frame, event, result):
            if (
                event == "return"
                and frame.f_code is _orm_transaction.Transaction.execute.__code__
                and type(result) is int
            ):
                sent.append(frame.f_locals["sql"])
                if result:
                    task.cancel()

        previous = sys.getprofile()
        task = asyncio.create_task(obj.adelete())
        sys.setprofile(cancel_after_child)
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            sys.setprofile(previous)
        assert sum(edge._meta.db_table in sql for sql in sent) == 1
        assert obj.pk is not None
        assert await nodes.filter(pk=obj.pk).aexists()
        assert await edges.filter(pk=link.pk).aexists()
        return {"ok": True}

    run(api)


def test_cascade_does_not_construct_extra_custom_q_objects(related, monkeypatch):
    node, edge, _ = related
    api = BoltAPI()
    original = Q.__init__
    unexpected = []

    def custom(self, *args, **kwargs):
        if kwargs.get("_connector") == Q.OR:
            unexpected.append(args)
        original(self, *args, **kwargs)

    @api.get("/write")
    async def write():
        obj = await node.objects.using(pg.ALIAS).acreate(name="a")
        await edge.objects.using(pg.ALIAS).acreate(right_id=obj.pk, left_id=obj.pk)
        with monkeypatch.context() as patch:
            patch.setattr(Q, "__init__", custom)
            assert (await obj.adelete())[0] == 2
        assert not unexpected
        return {"ok": True}

    run(api)


def test_insert_honors_backend_parameter_hook(record, monkeypatch):
    api = BoltAPI()

    def modify_insert_params(placeholder, params):
        return ["after" if value == "before" else value for value in params]

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        with monkeypatch.context() as patch:
            patch.setattr(connections[pg.ALIAS].ops, "modify_insert_params", modify_insert_params)
            obj = await rows.acreate(label="before")
        assert (await rows.aget(pk=obj.pk)).label == "after"
        return {"ok": True}

    run(api)


def test_bulk_update_honors_exact_lookup_in_case(record, monkeypatch):
    api = BoltAPI()

    def match_none(self, compiler, connection):
        return "FALSE", ()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="a", active=True)
        obj.active = F("active")
        obj.token = UUID(int=25)
        with monkeypatch.context() as patch:
            patch.setattr(IntegerFieldExact, "as_sql", match_none)
            assert await rows.abulk_update([obj], ["active", "token"]) == 1
        # Neither CASE matches. Django uses NULL for both columns.
        assert await rows.values_list("active", "token").aget(pk=obj.pk) == (None, None)
        return {"ok": True}

    run(api)


def test_bulk_create_ignores_unused_conflict_columns(related):
    node, _, _ = related
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = node.objects.using(pg.ALIAS)
        # Django resolves this reverse relation but needs no column unless it updates a conflict.
        await rows.abulk_create([node(name="a")], update_fields=["bucket"])
        await rows.abulk_create([node(name="b")], ignore_conflicts=True, unique_fields=["bucket"])
        assert [item.name async for item in rows.order_by("name")] == ["a", "b"]
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("override", ["method", "field_class"])
def test_update_rechecks_implicit_value_field_after_warmup(record, monkeypatch, override):
    api = BoltAPI()
    original = models.FloatField.get_db_prep_value
    calls = []

    def prepare(field, value, connection, prepared=False):
        calls.append((value, get_ident()))
        return original(field, value + 5, connection, prepared)

    class CustomFloatField(models.FloatField):
        get_db_prep_value = prepare

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="implicit")
        row = rows.filter(pk=obj.pk)
        assert await row.aupdate(count=F("count") + 1.0) == 1
        # The model has no FloatField. Django creates one for the literal.
        with monkeypatch.context() as patch:
            if override == "method":
                patch.setattr(models.FloatField, "get_db_prep_value", prepare)
            else:
                patch.setattr(models.fields, "FloatField", CustomFloatField)
            assert await row.aupdate(count=F("count") + 1.0) == 1
        [(value, owner)] = calls
        assert value == 1.0 and owner != get_ident()
        assert (await row.aget()).count == 7
        assert await row.aupdate(count=F("count") + 1.0) == 1
        assert (await row.aget()).count == 8
        return {"ok": True}

    run(api)


def test_update_resolves_live_source_and_assignment_columns(record, monkeypatch):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="remap", count=5, price=Decimal("9.00"))
        row = rows.filter(pk=obj.pk)
        fields = record._meta._forward_fields_map
        with monkeypatch.context() as patch:
            patch.setitem(fields, "price", fields["count"])
            assert await row.aupdate(count=F("price") + 1) == 1
        with monkeypatch.context() as patch:
            patch.setitem(fields, "count", fields["price"])
            assert await row.aupdate(count=F("price") + 1) == 1
        result = await row.aget()
        assert (result.count, result.price) == (6, Decimal("10.00"))
        return {"ok": True}

    run(api)


def test_update_resolves_live_pk_alias(record, monkeypatch):
    api = BoltAPI()

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="alias", count=37)
        row = rows.filter(label=obj.label)
        assert await row.aupdate(count=F("count") + 1) == 1
        fields = record._meta._forward_fields_map
        with monkeypatch.context() as patch:
            patch.setitem(fields, record._meta.pk.name, fields["count"])
            assert await row.aupdate(count=F("pk") + 1) == 1
        assert (await row.aget()).count == 39
        assert await row.aupdate(count=F("pk")) == 1
        assert (await row.aget()).count == obj.pk
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("override", ["query", "compiler_module"])
def test_update_respects_replaced_query_and_compiler_after_warmup(record, monkeypatch, override):
    api = BoltAPI()
    calls = []

    class AdjustedUpdate(models.sql.UpdateQuery):
        def add_update_values(self, values):
            calls.append(get_ident())
            return super().add_update_values({"count": values["count"] + 8})

    class RestrictedUpdate(SQLUpdateCompiler):
        def as_sql(self):
            calls.append(get_ident())
            sql, params = super().as_sql()
            return sql + " AND FALSE", params

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="override")
        row = rows.filter(pk=obj.pk)
        assert await row.aupdate(count=3) == 1
        with monkeypatch.context() as patch:
            if override == "query":
                patch.setattr(models.sql, "UpdateQuery", AdjustedUpdate)
            else:
                compiler = ModuleType(pg_compiler.__name__)
                vars(compiler).update(vars(pg_compiler))
                compiler.SQLUpdateCompiler = RestrictedUpdate
                patch.setitem(sys.modules, pg_compiler.__name__, compiler)
            changed = await row.aupdate(count=1)
        [owner] = calls
        assert owner != get_ident()
        assert (changed, (await row.aget()).count) == ((1, 9) if override == "query" else (0, 3))
        assert await row.aupdate(count=4) == 1
        assert (await row.aget()).count == 4
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_prebuilt_writes_follow_shared_predicates_and_transaction(record):
    api = BoltAPI()
    selected = record.objects.using(pg.ALIAS).filter(label="a", count__gte=1).prefetch_related("owner")
    query = selected.query
    predicate = next(term for term in query.where.children if term.lhs.target.name == "label")

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        owner = await rows.acreate(label="owner")
        a, b = await rows.abulk_create([record(label=s, count=1, owner=owner) for s in "ab"])
        a.count, b.count = 10, 20
        duplicate = record(pk=b.pk, count=30)
        with observe() as (counts, statements):
            assert await selected.aupdate(count=F("count") + 2) == 1
            predicate.rhs = "b"
            assert await selected.abulk_update([a, b, duplicate], ["count"]) == 1
            with pytest.raises(RuntimeError, match="rollback"):
                async with async_orm.atomic(pg.ALIAS) as tx:
                    with pytest.raises(NotSupportedError, match="without prefetches"):
                        await tx.update(selected, count=40)
                    assert await tx.update(selected.prefetch_related(None), count=40) == 1
                    assert await selected.adelete() == (1, {record._meta.label: 1})
                    raise RuntimeError("rollback")
        assert not counts, counts
        assert [sql.split()[0] for sql, _ in statements] == ["UPDATE", "UPDATE", "UPDATE", "DELETE"]
        assert selected.query is query
        assert (await rows.aget(pk=a.pk)).count == 3
        [current] = [row async for row in selected]
        assert (current.pk, current.count, current.owner.label) == (b.pk, 20, "owner")
        assert await selected.adelete() == (1, {record._meta.label: 1})
        assert selected._result_cache is None
        assert await selected.adelete() == (0, {})
        assert [row async for row in selected] == []
        return {"ok": True}

    run(api)


def test_prebuilt_writes_plan_after_routing_the_actual_write_target(record):
    api = BoltAPI()
    calls = []
    manager = record.objects.db_manager(hints={"marker": "test"})
    root = manager.all()
    selected = manager.filter(label="a")
    deleting = manager.filter(label="a")
    [predicate] = selected.query.where.children

    class Router:
        def db_for_read(self, model, **hints):
            return "default"

        def db_for_write(self, model, **hints):
            calls.append((get_ident(), hints))
            predicate.rhs = "b"
            return pg.ALIAS

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        a, b = await rows.abulk_create([record(label=s) for s in "ab"])
        a.count, b.count = 5, 7
        resolved = []
        with observe(resolved_on=resolved) as (counts, statements):
            assert await selected.aupdate(count=3) == 1
            assert (await rows.aget(pk=b.pk)).count == 3
            assert await root.abulk_update([a, b], ["count"], batch_size=1) == 2
            assert await deleting.adelete() == (1, {record._meta.label: 1})
        assert counts == {"SQLUpdateCompiler": 1}
        assert resolved == [("SQLUpdateCompiler", get_ident())]
        assert calls and all(call == (get_ident(), {"marker": "test"}) for call in calls)
        assert selected._for_write and root._for_write and not deleting._for_write
        assert [sql.split()[0] for sql, _ in statements] == ["UPDATE", "UPDATE", "UPDATE", "DELETE"]
        assert [row.count async for row in rows] == [7]
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)


def test_prebuilt_write_rechecks_query_hooks_after_warmup(record, monkeypatch):
    api = BoltAPI()
    selected = record.objects.using(pg.ALIAS).filter(label="a")
    [predicate] = selected.query.where.children
    setup = models.sql.UpdateQuery._setup_query

    def restrict(query):
        setup(query)
        query.add_q(Q(pk=-1))

    def clone(term):
        return type(term)(term.lhs, "b")

    class RestrictedDelete(models.sql.DeleteQuery):
        def get_compiler(self, *args, **kwargs):
            self.add_q(Q(pk=-1))
            return super().get_compiler(*args, **kwargs)

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.abulk_create([record(label=s) for s in "ab"])
        assert await selected.aupdate(count=1) == 1
        with monkeypatch.context() as patch:
            patch.setattr(type(predicate), "clone", clone, raising=False)
            assert await selected.aupdate(count=2) == 1
        with monkeypatch.context() as patch:
            patch.setattr(models.sql.UpdateQuery, "_setup_query", restrict)
            assert await selected.aupdate(count=3) == 0
        with monkeypatch.context() as patch:
            patch.setattr(models.sql, "DeleteQuery", RestrictedDelete)
            assert await selected.adelete() == (0, {})
        assert [row.count async for row in rows.order_by("label")] == [1, 2]
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_prebuilt_writes_reread_empty_in_and_null_predicates(record):
    api = BoltAPI()
    selected = record.objects.using(pg.ALIAS).filter(count__in=[1], active__isnull=True)
    predicates = {term.lookup_name: term for term in selected.query.where.children}
    values = predicates["in"].rhs

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        _, b, c = await rows.abulk_create(
            [record(label="a", count=1), record(label="b", count=2, active=False), record(label="c", count=2)]
        )
        b.count, c.count = 12, 99
        with observe() as (counts, statements):
            assert await selected.aupdate(count=F("count") + 10) == 1
            values.clear()
            assert await selected.aupdate(count=-1) == 0
            assert await selected.abulk_update([b, c], ["count"]) == 0
            assert await selected.adelete() == (0, {})
            values.extend([2, None, 2])
            predicates["isnull"].rhs = False
            assert await selected.abulk_update([b, c], ["count"]) == 1
            predicates["isnull"].rhs = True
            assert await selected.adelete() == (1, {record._meta.label: 1})
        assert not counts, counts
        assert [sql.split()[0] for sql, _ in statements] == ["UPDATE", "UPDATE", "DELETE"]
        assert [(row.label, row.count) async for row in rows.order_by("label")] == [("a", 11), ("b", 12)]
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("method", ["using", "filter", "update"])
def test_prebuilt_bulk_update_rechecks_scope_after_routing(record, monkeypatch, method):
    api = BoltAPI()
    selected = record.objects.db_manager(hints={"restrict": True}).filter(count=0)
    original = getattr(models.QuerySet, method)
    apply_filter = models.QuerySet.filter

    def restricted(qs, *args, **kwargs):
        return original(apply_filter(qs, label="a"), *args, **kwargs)

    class Router:
        def db_for_write(self, model, **hints):
            if hints.get("restrict") and getattr(models.QuerySet, method) is original:
                patch.setattr(models.QuerySet, method, restricted)
            return pg.ALIAS

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        a, b = await rows.abulk_create([record(label=s) for s in "ab"])
        a.count, b.count = 1, 2
        assert await selected.abulk_update([a, b], ["count"]) == 1
        return {"ok": True}

    with monkeypatch.context() as patch, override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)
    assert list(record.objects.using(pg.ALIAS).order_by("label").values_list("count", flat=True)) == [1, 0]


@pytest.mark.parametrize("method", ["_chain", "_filter_or_exclude_inplace", "add_q", "using"])
def test_root_bulk_update_keeps_custom_filter_scope(record, monkeypatch, method):
    api = BoltAPI()
    selected = record.objects.db_manager(hints={"restrict": True}).all()
    owner = {"using": selected, "add_q": Query}.get(method, models.QuerySet)
    original = getattr(owner, method)

    def restrict(*args, **kwargs):
        result = original(*args, **kwargs)
        if method == "add_q":
            original(args[0], Q(label="a"))
        else:
            target = args[0] if method == "_filter_or_exclude_inplace" else result
            target.query.add_q(Q(label="a"))
        return result

    class Router:
        def db_for_write(self, model, **hints):
            if hints.get("restrict"):
                patch.setattr(owner, method, restrict)
            return pg.ALIAS

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        a, b = await rows.abulk_create([record(label=s) for s in "ab"])
        a.count, b.count = 1, 2
        assert await selected.abulk_update([a, b], ["count"]) == 1
        return {"ok": True}

    with monkeypatch.context() as patch, override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)
    assert list(record.objects.using(pg.ALIAS).order_by("label").values_list("count", flat=True)) == [1, 0]


def test_fast_delete_observes_raw_delete_installed_by_router(record, monkeypatch):
    api = BoltAPI()
    selected = record.objects.db_manager(hints={"restrict": True}).all()
    raw_delete = models.QuerySet._raw_delete

    def restrict(qs, using):
        return raw_delete(qs.filter(label="a"), using)

    class Router:
        def db_for_write(self, model, **hints):
            if hints.get("restrict"):
                patch.setattr(models.QuerySet, "_raw_delete", restrict)
            return pg.ALIAS

    @api.get("/write")
    async def write():
        await record.objects.using(pg.ALIAS).abulk_create([record(label=s) for s in "ab"])
        assert await selected.adelete() == (1, {record._meta.label: 1})
        return {"ok": True}

    with monkeypatch.context() as patch, override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)
    assert list(record.objects.using(pg.ALIAS).values_list("label", flat=True)) == ["b"]


@pytest.mark.parametrize("wrapped", [False, True])
def test_first_pending_update_keeps_target_and_expression_at_connection_open(record, wrapped):
    rows = record.objects.using(pg.ALIAS)
    rows.bulk_create([record(label=label) for label in ("a", "b")])
    expression = models.F("count") + 1
    statements = []
    api = BoltAPI()

    def capture(execute, sql, params, many, context):
        if sql.startswith("UPDATE"):
            statements.append(sql)
        return execute(sql, params, many, context)

    @api.get("/write")
    async def write():
        selected = record.objects.using(pg.ALIAS).filter(label="a")
        opened = []

        def on_connect(sender, connection, **kwargs):
            if connection.alias != pg.ALIAS:
                return
            if not opened:
                # Django has already resolved the expression and copied the WHERE
                # node when a new connection runs its receivers.
                selected.query.where.children.clear()
                expression.rhs.value = 9
                opened.append(connection.alias)
            if wrapped:
                connection.execute_wrappers.append(capture)

        connection_created.connect(on_connect)
        try:
            assert await selected.aupdate(count=expression) == 1
        finally:
            connection_created.disconnect(on_connect)
        assert opened and not selected.query.where.children
        return {"ok": True}

    run(api)
    assert len(statements) == int(wrapped)
    assert list(rows.order_by("label").values_list("count", flat=True)) == [1, 0]


@pytest.mark.parametrize("during", ["routing", "connection"])
def test_update_copies_where_before_routing_and_connection_setup(record, during):
    api = BoltAPI()
    rows = record.objects.using(pg.ALIAS)
    rows.bulk_create([record(label=s) for s in "ab"])
    manager = record.objects.db_manager(hints={"restrict": True}) if during == "routing" else rows
    selected = manager.filter(label="a")
    where = selected.query.where
    [lookup] = where.children

    def mutate():
        # Django copies the WHERE structure, but retains the existing lookup.
        lookup.rhs = "b"
        where.children.clear()

    class Router:
        def db_for_write(self, model, **hints):
            if hints.get("restrict"):
                mutate()
            return pg.ALIAS

    def connected(sender, connection, **kwargs):
        if during == "connection" and connection.alias == pg.ALIAS:
            mutate()

    @api.get("/write")
    async def write():
        assert await selected.aupdate(count=4) == 1
        return {"ok": True}

    connection_created.connect(connected)
    try:
        with override_settings(DATABASE_ROUTERS=[Router()]):
            run(api)
    finally:
        connection_created.disconnect(connected)
    assert not where.children
    assert list(rows.order_by("label").values_list("count", flat=True)) == [0, 4]


@pytest.mark.parametrize("method", ["collect", "delete", "delete_batch", "do_query", "_chain"])
def test_delete_honors_custom_collector_and_query_methods(record, monkeypatch, method):
    api = BoltAPI()
    calls = []
    chain = models.QuerySet._chain

    def block(*args, **kwargs):
        calls.append(method)
        if method == "delete":
            return 0, {}
        return None if method == "collect" else 0

    def restricted(qs):
        clone = chain(qs)
        clone._raw_delete = block
        return clone

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        obj = await rows.acreate(label="keep")
        selected = rows.filter(pk=obj.pk)
        with monkeypatch.context() as patch:
            if method in ("delete_batch", "do_query"):
                patch.setattr(models.sql.DeleteQuery, method, block)
                count, _ = await obj.adelete(using=pg.ALIAS)
            else:
                if method == "_chain":
                    patch.setattr(models.QuerySet, method, restricted)
                else:
                    patch.setattr(Collector, method, block)
                count, _ = await selected.adelete()
        assert calls == [method]
        assert count == 0
        assert await rows.filter(label="keep").aexists()
        return {"ok": True}

    run(api)


@pytest.mark.parametrize("worker", [False, True])
def test_update_prepares_before_routing_and_uses_execution_alias(record, monkeypatch, worker):
    api = BoltAPI()
    value = models.Value(7)
    selected = record.objects.db_manager(hints={"restrict": True}).filter(label="a")
    routes = []
    adapters = []
    prepare = models.IntegerField.get_db_prep_save

    def late(*args, **kwargs):
        raise AssertionError("The UPDATE builder ran again after routing.")

    def adapt(field, operand, connection):
        adapters.append(get_ident())
        return prepare(field, operand, connection)

    class Router:
        def db_for_write(self, model, **hints):
            if not hints.get("restrict"):
                return pg.ALIAS
            routes.append(get_ident())
            if len(routes) == 1:
                for method in ("_setup_query", "add_update_values", "add_update_fields", "clear_select_clause"):
                    patch.setattr(models.sql.UpdateQuery, method, late)
                value.value = 999
                if worker:
                    patch.setattr(models.IntegerField, "get_db_prep_save", adapt)
                return "default"
            return pg.ALIAS

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.abulk_create([record(label=s) for s in "ab"])
        resolved = []
        with observe(resolved_on=resolved) as (counts, _):
            assert await selected.aupdate(count=value) == 1
        assert routes == [get_ident(), get_ident()]
        if worker:
            assert adapters and get_ident() not in adapters
        else:
            assert counts == {"SQLUpdateCompiler": 1}
            assert resolved == [("SQLUpdateCompiler", get_ident())]
        return {"ok": True}

    with monkeypatch.context() as patch, override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)
    assert list(record.objects.using(pg.ALIAS).order_by("label").values_list("count", flat=True)) == [7, 0]


@pytest.mark.parametrize("prebuilt", [False, True])
@pytest.mark.parametrize("routed", [False, True])
def test_update_clones_custom_lookup_once(record, monkeypatch, prebuilt, routed):
    api = BoltAPI()
    manager = record.objects.db_manager(None if routed else pg.ALIAS, hints={"restrict": True})
    selected = manager.filter(label="a")
    [lookup] = selected.query.where.children
    calls = []

    class Router:
        def db_for_write(self, model, **hints):
            return pg.ALIAS

    def clone(term):
        calls.append(term.rhs)
        return type(term)(term.lhs, "b")

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.abulk_create([record(label=s) for s in "ab"])
        target = selected if prebuilt else manager.filter(label="a")
        with monkeypatch.context() as patch:
            patch.setattr(type(lookup), "clone", clone, raising=False)
            assert await target.aupdate(count=4) == 1
        assert calls == ["a"]
        assert [r.count async for r in rows.order_by("label")] == [0, 4]
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        run(api)


def test_raw_delete_does_not_run_delete_query_setup(record, monkeypatch):
    api = BoltAPI()

    def setup(query):
        raise AssertionError("QuerySet._raw_delete() only clones the original query.")

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.abulk_create([record(label=s) for s in "ab"])
        with monkeypatch.context() as patch:
            patch.setattr(models.sql.DeleteQuery, "_setup_query", setup, raising=False)
            assert await rows.filter(label="a").adelete() == (1, {record._meta.label: 1})
        assert [r.label async for r in rows] == ["b"]
        return {"ok": True}

    run(api)


def test_update_setup_receives_filtered_query(record, monkeypatch):
    api = BoltAPI()
    setup = models.sql.UpdateQuery._setup_query
    seen = []

    def restrict(query):
        setup(query)
        seen.append(len(query.where.children))
        if query.where.children:
            query.add_q(Q(pk=-1))

    @api.get("/write")
    async def write():
        rows = record.objects.using(pg.ALIAS)
        await rows.acreate(label="keep")
        target = rows.filter(label="keep")
        with monkeypatch.context() as patch:
            patch.setattr(models.sql.UpdateQuery, "_setup_query", restrict)
            assert await target.aupdate(count=4) == 0
        assert seen == [1]
        assert (await rows.aget()).count == 0
        return {"ok": True}

    run(api)
