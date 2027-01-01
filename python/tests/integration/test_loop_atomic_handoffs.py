"""A copied async transaction context cannot write through another Django session."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import django
import httpx2
import pytest
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.conf import settings
from django.core.asgi import get_asgi_application
from django.db import NotSupportedError, connections, models
from django.db.backends.utils import CursorWrapper
from django.http import JsonResponse
from django.test import override_settings
from django.urls import path


@pytest.mark.postgres
def test_standalone_atomic_handoffs(postgres_database, tmp_path):
    import django_bolt  # noqa: PLC0415

    # Use a fresh process so standalone ASGI registration, the default
    # executor, and Django's SQLite alias cannot leak into other tests.
    root = str(Path(django_bolt.__file__).resolve().parent.parent)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    env.pop("DJANGO_SETTINGS_MODULE", None)
    env.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
    result = subprocess.run(
        [sys.executable, __file__],
        env=env,
        input=json.dumps([postgres_database, str(tmp_path / "other.sqlite3")]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    params, sqlite = json.load(sys.stdin)
    settings.configure(
        SECRET_KEY="transaction-test",
        ALLOWED_HOSTS=["testserver"],
        DEBUG_PROPAGATE_EXCEPTIONS=True,
        ROOT_URLCONF=__name__,
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": params.pop("dbname"),
                "USER": params.pop("user", ""),
                "PASSWORD": params.pop("password", ""),
                "HOST": params.pop("host", ""),
                "PORT": params.pop("port", ""),
                "OPTIONS": params,
            },
            "other": {"ENGINE": "django.db.backends.sqlite3", "NAME": sqlite},
        },
        INSTALLED_APPS=["django_bolt.orm"],
        BOLT_ASYNC_ORM_WRITES_ON_LOOP=True,
    )
    execute_method = CursorWrapper._execute_with_wrappers
    django.setup()
    from django_bolt import async_orm

    class Event(models.Model):
        name = models.TextField()

        class Meta:
            app_label = "handoff"

    for alias in ("default", "other"):
        with connections[alias].schema_editor() as editor:
            editor.create_model(Event)

    def write(alias="default"):
        Event.objects.using(alias).create(name="escaped")

    async def rollback():
        with pytest.raises(ValueError, match="roll back"):
            async with async_orm.atomic():
                await Event.objects.acreate(name="leased")
                with pytest.raises(NotSupportedError):
                    await sync_to_async(write)()
                with pytest.raises(NotSupportedError):
                    await sync_to_async(write, thread_sensitive=False)()
                with pytest.raises(NotSupportedError):
                    await asyncio.to_thread(write)
                async with ThreadSensitiveContext(), async_orm.atomic():
                    with pytest.raises(NotSupportedError):
                        await sync_to_async(write)()
                with pytest.raises(NotSupportedError):
                    await asyncio.to_thread(write, "other")
                assert await asyncio.to_thread(str, 42) == "42"
                assert await Event.objects.acount() == 1
                raise ValueError("roll back")

    async def view(request):
        await rollback()
        return JsonResponse({"ok": True})

    urlpatterns = [path("", view)]

    async def cancel_during_reconfiguration():
        ready = asyncio.Event()

        async def leased():
            async with async_orm.atomic():
                await Event.objects.acreate(name="cancelled")
                ready.set()
                await asyncio.Future()

        task = asyncio.create_task(leased())
        await asyncio.wait_for(ready.wait(), timeout=5)
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
            async_orm.configure()
            # The independent caller has no lease. Its worker may read
            # committed rows while the other task retains its guard.
            assert await asyncio.to_thread(Event.objects.count) == 0
            assert CursorWrapper._execute_with_wrappers is not execute_method
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert CursorWrapper._execute_with_wrappers is execute_method
        async_orm.configure()

    async def run():
        # A single executor thread makes reuse of already open cursors deterministic.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        await rollback()
        cursor = await asyncio.to_thread(lambda: connections["default"].cursor())
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=get_asgi_application()), base_url="http://testserver"
        ) as client:
            response = await client.get("/")
            assert response.json() == {"ok": True}

        async with async_orm.atomic():
            # CursorWrapper itself doesn't check thread ownership on execute.
            with pytest.raises(NotSupportedError):
                cursor.execute("INSERT INTO handoff_event (name) VALUES (%s)", ["escaped"])
            with pytest.raises(NotSupportedError, match="leased"):
                await asyncio.to_thread(cursor.callproc, "unused")
            with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
                async_orm.configure()
                with pytest.raises(NotSupportedError):
                    await asyncio.to_thread(
                        cursor.executemany, "INSERT INTO handoff_event (name) VALUES (%s)", [["escaped"]]
                    )
            async_orm.configure()
            with pytest.raises(NotSupportedError):
                await asyncio.to_thread(cursor.execute, "SELECT 1")
        await asyncio.to_thread(cursor.execute, "SELECT 42")
        assert await asyncio.to_thread(cursor.fetchone) == (42,)
        await asyncio.to_thread(cursor.close)
        # A cursor from the Django wrapper on this loop still owns a
        # different PostgreSQL session from the leased transaction.
        wrapper = connections["default"]
        wrapper.inc_thread_sharing()
        try:
            held = await asyncio.to_thread(wrapper.cursor)
            try:
                async with async_orm.atomic():
                    with pytest.raises(NotSupportedError):
                        held.execute("INSERT INTO handoff_event (name) VALUES (%s)", ["escaped"])
            finally:
                await asyncio.to_thread(held.close)
                await asyncio.to_thread(wrapper.close)
        finally:
            wrapper.dec_thread_sharing()
        await cancel_during_reconfiguration()
        for alias in ("default", "other"):
            rows = Event.objects.using(alias)
            assert await rows.acount() == 0
            await asyncio.to_thread(write, alias)
            assert await rows.acount() == 1

        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
            async_orm.configure()
            assert CursorWrapper._execute_with_wrappers is execute_method

        with patch.object(
            CursorWrapper, "_execute_with_wrappers", lambda *args, **kwargs: execute_method(*args, **kwargs)
        ):
            replacement = CursorWrapper._execute_with_wrappers
            async_orm.configure()
            assert CursorWrapper._execute_with_wrappers is replacement
            with pytest.raises(NotSupportedError, match="cursor methods"):
                async with async_orm.atomic():
                    pytest.fail("an unguarded worker could write outside the transaction")
            assert await Event.objects.acount() == 1
        async_orm.configure()
        await asyncio.to_thread(connections.close_all)
        async_orm.close_loop_connections()

    asyncio.run(run())
    connections.close_all()
