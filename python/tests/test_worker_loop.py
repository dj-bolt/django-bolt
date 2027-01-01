"""Unit coverage for WorkerLoop helpers that lean on private asyncio APIs.

The dispatch helpers use ``asyncio.events._get_running_loop`` /
``_set_running_loop``. These are stable across CPython 3.12-3.14 but private;
this test fails loudly if a future CPython moves them.
"""

from __future__ import annotations

import asyncio
import contextvars
import socket
import subprocess
import sys
import threading

import pytest

from django_bolt import BoltAPI
from django_bolt._worker_loop import start_worker_task, worker_sync_dispatch
from django_bolt.responses import PlainText
from django_bolt.testing import TestClient


def test_sync_dispatch_installs_and_restores_the_loop():
    loop = asyncio.new_event_loop()
    try:
        assert worker_sync_dispatch(lambda _: asyncio.get_running_loop(), None, loop) is loop
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
    finally:
        loop.close()


def test_dispatch_restores_the_loop_if_the_handler_does_not_return_a_coroutine():
    loop = asyncio.new_event_loop()

    def boom(_request):
        assert asyncio.get_running_loop() is loop
        raise ValueError("boom")

    try:
        failure = loop.create_future()
        start_worker_task(boom, None, loop, failure)
        with pytest.raises(ValueError, match="boom"):
            failure.result()
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
    finally:
        loop.close()


# The loops of the test workers live as long as the process. The first request
# of this script makes them while a test pool replaces the default pool, as the
# `single_thread_pool` fixture of test_broken_connection_recovery.py does.
_REPLACED_POOL = """
import asyncio
import concurrent.futures

import django
from django.conf import settings

settings.configure(DEBUG=False)
django.setup()

from django_bolt import BoltAPI, concurrency
from django_bolt.testing import TestClient

api = BoltAPI()


@api.get("/offload")
async def offload():
    return {"value": await asyncio.get_running_loop().run_in_executor(None, int, "7")}


pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
concurrency._default_executor = pool
with TestClient(api) as client:
    assert client.get("/offload").json() == {"value": 7}
pool.shutdown()
concurrency._default_executor = None

with TestClient(api) as client:
    response = client.get("/offload")
assert response.status_code == 200, response.text
assert response.json() == {"value": 7}
"""


def test_a_loop_uses_the_default_pool_of_the_moment():
    """A loop that outlives a pool must not keep it: run_in_executor(None) uses the current pool."""
    result = subprocess.run([sys.executable, "-c", _REPLACED_POOL], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="WorkerLoop file-descriptor watching requires Unix")
def test_descriptor_watchers_accept_and_use_a_context():
    """Python 3.15 transports call loop._add_reader/_add_writer with context=..."""
    api = BoltAPI()
    var = contextvars.ContextVar("var", default="unset")

    @api.get("/watch")
    async def watch():
        loop = asyncio.get_running_loop()
        left, right = socket.socketpair()
        seen = {}
        done = asyncio.Event()

        def on_readable():
            seen["reader"] = var.get()
            loop._remove_reader(left)
            done.set()

        def on_writable():
            seen["writer"] = var.get()
            loop._remove_writer(right)
            right.send(b"x")

        context = contextvars.copy_context()
        context.run(var.set, "watched")
        try:
            loop._add_reader(left, on_readable, context=context)
            loop._add_writer(right, on_writable, context=context)
            await asyncio.wait_for(done.wait(), 5)
        finally:
            loop._remove_reader(left)
            loop._remove_writer(right)
            left.close()
            right.close()
        return seen

    with TestClient(api) as client:
        response = client.get("/watch")
    assert response.status_code == 200, response.text
    assert response.json() == {"reader": "watched", "writer": "watched"}


def test_a_timer_callback_runs_in_the_context_that_the_caller_gives():
    """``call_later(..., context=...)`` runs the callback in that context.

    With no ``context``, the callback runs in a copy of the context of the caller.
    """
    api = BoltAPI()
    var = contextvars.ContextVar("var", default="unset")

    @api.get("/timers")
    async def timers():
        loop = asyncio.get_running_loop()
        seen = {}
        both_called = asyncio.Event()

        def record(name):
            seen[name] = var.get()
            if len(seen) == 2:
                both_called.set()

        context = contextvars.copy_context()
        context.run(var.set, "given")
        var.set("caller")
        loop.call_later(0.01, record, "with-context", context=context)
        loop.call_later(0.01, record, "no-context")
        await asyncio.wait_for(both_called.wait(), timeout=5)
        return seen

    with TestClient(api) as client:
        response = client.get("/timers")
    assert response.status_code == 200, response.text
    assert response.json() == {"with-context": "given", "no-context": "caller"}


def test_a_callback_that_raises_system_exit_goes_to_the_exception_handler_of_the_loop():
    """``Handle._run`` lets SystemExit escape. The loop reports it, and the worker serves the next request."""
    api = BoltAPI()

    @api.get("/exit-in-callback")
    async def exit_in_callback():
        loop = asyncio.get_running_loop()
        reports = []
        reported = asyncio.Event()

        def stop():
            raise SystemExit(3)

        def report(_loop, context):
            reports.append(context)
            reported.set()

        # The loop lives as long as the process, so put its handler back.
        previous = loop.get_exception_handler()
        loop.set_exception_handler(report)
        try:
            handle = loop.call_soon(stop)
            await asyncio.wait_for(reported.wait(), timeout=5)
        finally:
            loop.set_exception_handler(previous)
        return [
            {
                "message": report["message"],
                "exception": repr(report["exception"]),
                "is_the_handle": report["handle"] is handle,
            }
            for report in reports
        ]

    with TestClient(api) as client:
        response = client.get("/exit-in-callback")
        next_response = client.get("/exit-in-callback")
    assert response.status_code == 200, response.text
    assert response.json() == [
        {"message": "Exception in WorkerLoop callback", "exception": "SystemExit(3)", "is_the_handle": True}
    ]
    assert next_response.status_code == 200, next_response.text


def test_sync_dispatch_restores_the_outer_loop_on_an_error():
    outer = asyncio.new_event_loop()
    inner = asyncio.new_event_loop()

    def dispatch(request):
        assert asyncio.get_running_loop() is inner
        raise ValueError(request)

    async def run():
        with pytest.raises(ValueError, match="test"):
            worker_sync_dispatch(dispatch, "test", inner)
        assert asyncio.get_running_loop() is outer

    try:
        outer.run_until_complete(run())
    finally:
        inner.close()
        outer.close()


@pytest.mark.parametrize(("suspend", "factory"), [(False, False), (True, False), (False, True)])
def test_dispatch_gives_the_resolver_the_original_task(suspend, factory):
    """Pass the Task to the same callback for an immediate and a deferred result."""
    api = BoltAPI()
    value = contextvars.ContextVar("value")

    @api.get("/dispatch")
    async def endpoint():
        loop = asyncio.get_running_loop()
        completed = loop.create_future()

        async def dispatch(request):
            value.set(request)
            if suspend:
                await asyncio.sleep(0)
            return id(asyncio.current_task()), value.get()

        def deferred_task(loop, coro):
            return asyncio.Task(coro, loop=loop, name="deferred")

        value.set("parent")
        previous = loop.get_task_factory()
        try:
            if factory:
                loop.set_task_factory(deferred_task)
            start_worker_task(dispatch, "child", loop, completed.set_result)
        finally:
            loop.set_task_factory(previous)
        immediate = completed.done()
        task = await asyncio.wait_for(completed, 2)
        child, result = task.result()
        return {
            "same": id(task) == child,
            "immediate": immediate,
            "custom": task.get_name() == "deferred",
            "result": result,
            "parent": value.get(),
        }

    with TestClient(api) as client:
        response = client.get("/dispatch")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "same": True,
        "immediate": not (suspend or factory),
        "custom": factory,
        "result": "child",
        "parent": "parent",
    }


@pytest.mark.parametrize("suspend", [False, True])
def test_the_worker_releases_response_metadata_when_it_parses_the_wire(suspend):
    """Release the status on the worker before another thread attaches to Python."""
    api = BoltAPI()
    created = []
    released = []

    class Status(int):
        def __del__(self):
            released.append(threading.get_ident())

    @api.get("/wire")
    async def endpoint():
        if suspend:
            await asyncio.sleep(0)
        created.append(threading.get_ident())
        return PlainText("ok", status_code=Status(201))

    with TestClient(api) as client:
        for _ in range(3):
            response = client.get("/wire")
            assert response.status_code == 201, response.text
            assert response.text == "ok"
            assert released == created
