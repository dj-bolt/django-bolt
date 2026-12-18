"""Preserve session state that Django SQL hooks establish during compilation."""

from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.backends.signals import connection_created
from django.test import override_settings

from django_bolt import BoltAPI, async_orm
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("native", [True, False])
def test_compiled_session_value_survives_dispatch(on_loop, native):
    expected = []

    class SessionValue(models.Func):
        output_field = models.TextField()

        def as_postgresql(self, compiler, connection):
            assert connection is connections[pg.ALIAS]
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_backend_pid(), set_config('bolt_test.marker', %s, false)",
                    [f"value-{len(expected)}"],
                )
                pid, marker = cursor.fetchone()
            expected.append(f"{pid}:{marker}")
            return "pg_backend_pid()::text || ':' || current_setting('bolt_test.marker', true)", []

    def rows():
        return pg._posts().filter(title="Loops").annotate(marker=SessionValue()).values_list("marker", flat=True)

    @sync_to_async
    def fetch():
        # The second compilation starts with an already open connection.
        return rows().get(), rows().get()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert list(await fetch()) == expected
        assert len(expected) == 2
        if native:
            value = await rows().aget()
            assert len(expected) == 3
            assert value == expected[-1]
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_NATIVE=native):
        check(api)


def test_failed_compiler_preserves_new_connection_wrapper(on_loop, loop_selects):
    observed = []

    def observe(execute, sql, params, many, context):
        observed.append(sql)
        return execute(sql, params, many, context)

    def install(sender, connection, **kwargs):
        if connection.alias == pg.ALIAS and connection is connections[pg.ALIAS]:
            connection.execute_wrappers.append(observe)

    class Broken(models.Func):
        output_field = models.IntegerField()

        def as_postgresql(self, compiler, connection):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            raise ValueError("cannot render")

    @sync_to_async
    def fetch():
        db = connections[pg.ALIAS]
        db.close()
        previous = list(db.execute_wrappers)
        connection_created.connect(install)
        try:
            with pytest.raises(ValueError, match="cannot render"):
                pg._posts().annotate(value=Broken()).get(title="Loops")
            assert db.execute_wrappers == [*previous, observe]
            assert observed == ["SELECT 1"]
        finally:
            connection_created.disconnect(install)
            db.execute_wrappers[:] = previous
        return pg._posts().count()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await fetch() == 3
        assert len(loop_selects) == 1
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("outer", ["insert", "update"])
def test_nested_orm_write_establishes_the_outer_statement_session(on_loop, loop_selects, outer):
    calls = []

    class NestedWrite(models.Func):
        output_field = models.TextField()

        def as_postgresql(self, compiler, connection):
            # Only the nested ORM statement touches the database directly.
            # Its session setting must be visible to the surrounding write.
            child = Tag.objects.using(connection.alias).create(
                name="hook-child",
                description=models.expressions.RawSQL(
                    "set_config('bolt_test.child', pg_backend_pid()::text, false)", ()
                ),
            )
            calls.append(child.pk)
            return "pg_backend_pid()::text || ':' || COALESCE(current_setting('bolt_test.child', true), 'lost')", []

    @sync_to_async
    def write():
        tags = Tag.objects.using(pg.ALIAS)
        if outer == "insert":
            parent = tags.create(name="hook-parent", description=NestedWrite())
            assert parent.pk
        else:
            assert tags.filter(name="rust").update(name="hook-parent", description=NestedWrite()) == 1
        assert len(calls) == 1 and calls[0]
        return list(
            tags.filter(name__in=["hook-child", "hook-parent"]).order_by("name").values_list("description", flat=True)
        )

    api = BoltAPI()

    @api.get("/read")
    async def read():
        child, parent = await write()
        assert parent == f"{child}:{child}"
        # The subsequent independent read is eligible for the loop again.
        assert len(loop_selects) == 1
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
