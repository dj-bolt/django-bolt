"""Verify app registration in fresh Django processes without a Bolt server."""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import django
import httpx2
import pytest
from asgiref.sync import SyncToAsync, ThreadSensitiveContext, async_to_sync, sync_to_async
from django.conf import settings
from django.core.asgi import get_asgi_application
from django.db import NotSupportedError, connection, models, transaction
from django.db.models.sql.compiler import SQLCompiler
from django.http import JsonResponse
from django.urls import path
from django.utils.connection import BaseConnectionHandler


def run_django(database, **flags):
    import django_bolt  # noqa: PLC0415

    # Use the same build as pytest, including when pytest adds the source
    # directory to sys.path or preloads a free-threaded wheel.
    env = os.environ.copy()
    root = str(Path(django_bolt.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    env.pop("DJANGO_SETTINGS_MODULE", None)
    env.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
    result = subprocess.run(
        [sys.executable, __file__],
        env=env,
        input=json.dumps([database, flags]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Event loop is closed" not in result.stderr, result.stderr


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["reads", "writes", "disabled"])
def test_register_orm_app_on_postgresql(postgres_database, mode, monkeypatch):
    if mode == "reads":
        monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "4")
        monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "8")
    params = postgres_database.copy()
    database = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": params.pop("dbname"),
        "USER": params.pop("user", ""),
        "PASSWORD": params.pop("password", ""),
        "HOST": params.pop("host", ""),
        "PORT": params.pop("port", ""),
        "OPTIONS": params,
    }
    flags = {
        "reads": {},
        "writes": {"BOLT_ASYNC_ORM_WRITES_ON_LOOP": True},
        "disabled": {"BOLT_ASYNC_ORM_ON_LOOP": False},
    }
    run_django(database, **flags[mode])


def test_register_orm_app_on_sqlite(tmp_path):
    # SQLite must continue to work through Django, including across threads.
    run_django({"ENGINE": "django.db.backends.sqlite3", "NAME": str(tmp_path / "test.sqlite3")})


if __name__ == "__main__":
    db, options = json.load(sys.stdin)
    settings.configure(
        SECRET_KEY="standalone",
        DEBUG_PROPAGATE_EXCEPTIONS=True,
        ALLOWED_HOSTS=["testserver"],
        DATABASES={"default": db},
        INSTALLED_APPS=["django_bolt.orm"],
        ROOT_URLCONF=__name__,
        **options,
    )
    # Observe Django and asgiref without replacing either entry point.
    compiled, handoffs, lookups = [], [], []
    monitor = sys.monitoring
    tool = next(slot for slot in range(6) if monitor.get_tool(slot) is None)
    monitor.use_tool_id(tool, "standalone ORM test")
    traces = {
        SQLCompiler.as_sql.__code__: compiled,
        SyncToAsync.thread_handler.__code__: handoffs,
        BaseConnectionHandler.__getitem__.__code__: lookups,
    }

    def observe(code, offset):
        traces[code].append(threading.get_ident())

    monitor.register_callback(tool, monitor.events.PY_START, observe)
    for code in traces:
        monitor.set_local_events(tool, code, monitor.events.PY_START)
    # Django can copy managers before Bolt loads, which caches slot
    # metadata on the base class as well as later manager subclasses.
    models.Manager().db_manager()
    django.setup()

    from django.db.backends.postgresql.compiler import SQLCompiler as PGCompiler

    from django_bolt import _orm_resolved, async_orm

    # Inspect successful native SELECTs as well as Django's as_sql().
    # Register after setup so the imports cannot affect app registration.
    resolved = _orm_resolved.compile_statement.__code__

    def observe_native(code, offset, result):
        if result is not None and type(sys._getframe(1).f_locals["compiler"]) is PGCompiler:
            compiled.append(threading.get_ident())

    monitor.register_callback(tool, monitor.events.PY_RETURN, observe_native)
    monitor.set_local_events(tool, resolved, monitor.events.PY_RETURN)

    class Products(models.QuerySet):
        def stocked(self):
            return self.filter(quantity__gt=0)

    class Product(models.Model):
        quantity = models.IntegerField()
        objects = Products.as_manager()

        class Meta:
            app_label = "shop"

    with connection.schema_editor() as editor:
        editor.create_model(Product)
    product = Product.objects.create(quantity=1)

    reads = connection.vendor == "postgresql" and options.get("BOLT_ASYNC_ORM_ON_LOOP", True)
    writes = options.get("BOLT_ASYNC_ORM_WRITES_ON_LOOP", False)
    calls = []
    execute = async_orm._Statement.execute

    def trace(statement, sql, params=None):
        calls.append((asyncio.get_running_loop(), statement.link, sql.split()[0]))
        return execute(statement, sql, params)

    @sync_to_async
    def inventory():
        # Arbitrary application code, including a raw cursor and a write.
        # Only the two ORM statements are candidates for loop execution.
        with connection.cursor() as cursor:
            cursor.execute("SELECT 42")
            assert cursor.fetchone() == (42,)
        qs = Product.objects.stocked()
        return qs.update(quantity=1), list(qs.values_list("quantity", flat=True))

    async def check_thread_state():
        # One sync call enters a context. The next must see its thread's connection.
        observed = []

        def record(execute, sql, params, many, context):
            observed.append(sql)
            return execute(sql, params, many, context)

        @contextmanager
        def uncommitted():
            with transaction.atomic():
                Product.objects.create(quantity=2)
                yield
                transaction.set_rollback(True)

        @contextmanager
        def wrapped():
            with connection.execute_wrapper(record):
                yield

        qs = Product.objects.stocked()
        count = sync_to_async(qs.count)

        class Custom(SyncToAsync):
            def thread_handler(self, *args, **kwargs):
                observed_handlers.append(threading.get_ident())
                return super().thread_handler(*args, **kwargs)

        observed_handlers = []
        for state, expected, adapt in (
            (uncommitted(), 2, sync_to_async),
            (wrapped(), 1, sync_to_async),
            (uncommitted(), 2, lambda fn: sync_to_async(fn, context=contextvars.copy_context())),
            (uncommitted(), 2, Custom),
        ):
            start = len(calls)
            # Both tasks share the same asgiref executor. The second call
            # must queue behind the first even before __enter__ returns.
            opening = asyncio.create_task(adapt(state.__enter__)())
            queued = asyncio.create_task(count())
            await opening
            try:
                assert await queued == expected
                assert await count() == expected
                assert await qs.acount() == expected
                assert len(calls) == start, (expected, observed, calls[start:])
            finally:
                await sync_to_async(state.__exit__)(None, None, None)
            assert await count() == 1
            assert len(calls) == start + int(reads)
        assert len(observed) == 3
        assert len(observed_handlers) == 1 and observed_handlers[0] != threading.get_ident()

    async def exercise():
        await check_thread_state()
        qs = Product.objects.stocked()
        before = len(calls)
        compiled.clear()
        handoffs.clear()
        assert await inventory() == (1, [1])
        assert len(handoffs) == 1 and handoffs[0] != threading.get_ident()
        assert compiled == [threading.get_ident() if reads else handoffs[0]], compiled
        expected = (["UPDATE"] if writes else []) + (["SELECT"] if reads else [])
        assert [(loop, verb) for loop, _, verb in calls[before:]] == [
            (asyncio.get_running_loop(), verb) for verb in expected
        ]
        start = len(calls)
        handoffs.clear()
        assert await sync_to_async(qs.count)() == 1
        assert await sync_to_async(qs.get)(pk=product.pk) == product
        assert await sync_to_async(Product.objects.get)(pk=product.pk) == product
        assert await sync_to_async(list)(qs.all()) == [product]
        assert len(handoffs) == (0 if reads else 4), handoffs
        assert [verb for _, _, verb in calls[start:]] == (["SELECT"] * 4 if reads else [])
        start = len(calls)
        # Resolve the backend on the first async QuerySet call.
        assert await qs.acount() == 1
        assert [verb for _, _, verb in calls[start:]] == (["SELECT"] if reads else [])
        start = len(calls)
        lookups.clear()
        assert (await qs.aget(pk=product.pk)).quantity == 1
        # A warm PostgreSQL read resolves the request wrapper once. SQLite stays entirely on the worker.
        assert lookups.count(threading.get_ident()) == int(reads), lookups
        assert [verb for _, _, verb in calls[start:]] == (["SELECT"] if reads else [])
        if writes:
            async with async_orm.atomic():
                assert await qs.aupdate(quantity=2) == 1
                assert (await qs.aget()).quantity == 2
                with pytest.raises(NotSupportedError):
                    await sync_to_async(qs.count)()
                assert await qs.aupdate(quantity=1) == 1
            operations = calls[start + 1 :]
            assert [verb for _, _, verb in operations] == ["BEGIN", "UPDATE", "SELECT", "UPDATE", "COMMIT"]
            assert len({link for _, link, _ in operations}) == 1
        else:
            # Registering the app alone must never opt writes into the loop.
            before = len(calls)
            assert await qs.aupdate(quantity=1) == 1
            assert len(calls) == before
        assert all(loop is asyncio.get_running_loop() for loop, _, _ in calls[start:])

    async def view(request):
        await exercise()
        return JsonResponse({"ok": True})

    async def counts(request):
        qs = Product.objects.stocked()
        assert await sync_to_async(qs.count)() == 1
        assert await qs.acount() == 1
        return JsonResponse({"ok": True})

    urlpatterns = [path("", view), path("counts", counts)]

    async def request_asgi(url="/"):
        transport = httpx2.ASGITransport(app=get_asgi_application())
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(url)
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}

    async def sensitive():
        async with ThreadSensitiveContext():
            assert await inventory() == (1, [1])
            assert await Product.objects.stocked().acount() == 1

    async def outer_context():
        # ASGIHandler enters ThreadSensitiveContext re-entrantly. Permission
        # to use the loop must expire when the nested request ends.
        async with ThreadSensitiveContext():
            await request_asgi()
            before = len(calls)
            assert await Product.objects.stocked().acount() == 1
            assert len(calls) == before

            # A wrapper can also predate the nested ASGI request.
            observed = []

            def record(execute, sql, params, many, context):
                observed.append(sql)
                return execute(sql, params, many, context)

            @contextmanager
            def watch():
                with connection.execute_wrapper(record):
                    yield

            scope = watch()
            await sync_to_async(scope.__enter__)()
            try:
                await request_asgi("/counts")
                assert len(observed) == 2 and len(calls) == before, observed
            finally:
                await sync_to_async(scope.__exit__)(None, None, None)

    async def close_early():
        stream = Product.objects.stocked().aiterator(chunk_size=1)
        try:
            assert (await anext(stream)).pk == product.pk
        finally:
            await stream.aclose()

    async def concurrent_read():
        loop = asyncio.get_running_loop()
        await asyncio.to_thread(barrier.wait)
        assert await Product.objects.stocked().acount() == 1
        await asyncio.to_thread(barrier.wait)
        async_orm.close_loop_connections()
        assert await Product.objects.stocked().acount() == 1
        return loop

    async def cancel_one_read():
        async def read(n):
            [(pid, value, _)] = await async_orm.fetch(
                "default", "SELECT pg_backend_pid(), %s::int, pg_advisory_xact_lock(42)", (n,)
            )
            return pid, value

        for n in range(4):
            pid, _ = await read(n)
        # Keep the pipeline busy until one waiter cancels. The other
        # replies must still reach their original tasks on this loop.
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks, async_orm.transaction() as tx:
            await tx.fetch("SELECT pg_advisory_xact_lock(42)")
            burst = [tasks.create_task(read(n)) for n in range(8)]
            probe = "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))"
            while await tx.fetch(probe, (pid,)) != [(True,)]:
                await asyncio.sleep(0)
            burst[3].cancel()
            with pytest.raises(asyncio.CancelledError):
                await burst[3]
        assert [task.result() for task in burst if not task.cancelled()] == [(pid, n) for n in range(8) if n != 3]

    def run_loop():
        return asyncio.run(concurrent_read(), debug=True)

    with patch.object(async_orm._Statement, "execute", trace):
        # Neither an explicit thread-sensitive scope nor a caller's existing
        # synchronous transaction can move onto an independent connection.
        asyncio.run(sensitive())
        with transaction.atomic():
            Product.objects.create(quantity=3)
            assert async_to_sync(Product.objects.stocked().acount)() == 2
            transaction.set_rollback(True)
        assert not calls

        if reads:
            # Two simultaneously live loops must not share sockets. Closing
            # a loop's own pool should allow a fresh connection immediately.
            barrier = threading.Barrier(2, timeout=5)
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(run_loop) for _ in range(2)]
                loops = {future.result() for future in futures}
            assert len(loops) == 2
            for owner in loops:
                assert len([link for loop, link, _ in calls if loop is owner]) == 2
            assert len({link.pool for _, link, _ in calls}) == 4
            assert all(link.closed for _, link, _ in calls)

            before = len(calls)
            asyncio.run(close_early(), debug=True)
            assert [verb for _, _, verb in calls[before:]] == ["DECLARE", "FETCH", "CLOSE"]
            assert all(link.closed for _, link, _ in calls)

        for operation in (exercise, request_asgi, outer_context):
            asyncio.run(operation(), debug=True)
            assert all(link.closed for _, link, _ in calls)
    for code in traces:
        monitor.set_local_events(tool, code, 0)
    monitor.set_local_events(tool, resolved, 0)
    monitor.register_callback(tool, monitor.events.PY_RETURN, None)
    monitor.register_callback(tool, monitor.events.PY_START, None)
    monitor.free_tool_id(tool)
    if reads and not writes:
        with pytest.MonkeyPatch.context() as timing:
            timing.setattr(async_orm, "_SLOW_MARGIN", 1.0)
            asyncio.run(cancel_one_read(), debug=True)
    connection.close()
