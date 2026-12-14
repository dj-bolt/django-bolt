"""Lifecycle and request affinity for Django applications on ordinary asyncio loops."""

from __future__ import annotations

import asyncio
import contextvars
import os
from typing import Any

from asgiref.sync import SyncToAsync
from django.core.handlers.asgi import ASGIHandler
from django.core.signals import request_finished, request_started
from django.db import connections
from django.db.backends.signals import connection_created

from . import concurrency

installed = False


class _Affinity:
    """Track the connection state on one serial asgiref executor."""

    def __init__(self):
        self.pending = set()
        self.busy = False

    @property
    def active(self) -> bool:
        # Sibling tasks can start after submission but before the worker
        # enters thread_handler(). Each submission owns one item, even across loops.
        return bool(self.pending) or self.busy


class TrackedCall:
    """Keep asgiref's context, executor selection and any custom thread handler."""

    __slots__ = ("call", "owner")

    def __init__(self, call, owner):
        self.call = call
        self.owner = owner

    def __getattr__(self, name):
        return getattr(self.call, name)

    def thread_handler(self, *args, **kwargs):
        # The caller can be cancelled while this function is still running.
        # Only the executor thread changes its state.
        self.owner.busy = True
        try:
            return self.call.thread_handler(*args, **kwargs)
        finally:
            self.owner.busy = any(
                db.in_atomic_block
                or db.needs_rollback
                or (db.connection is not None and not db.autocommit)
                or db.force_debug_cursor
                or any(wrapper is not _guard_sql for wrapper in db.execute_wrappers)
                for db in connections.all(initialized_only=True)
            )


# Plain asyncio uses one asgiref executor. An ASGI request has its own.
_default_affinity = _Affinity()


def affinity(context):
    return _default_affinity if context is None else context._bolt_orm_affinity


def _guard_sql(execute, sql, params, many, context):
    if concurrency._atomic.get() is not None:
        concurrency._reject_thread_query()
    return execute(sql, params, many, context)


def _guard_connection(sender, connection, **kwargs):
    """Guard the request's sync wrappers, never the loop's detached connections."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    if (
        getattr(context, "_bolt_django_request", False)
        and connection in connections.all(initialized_only=True)
        and _guard_sql not in connection.execute_wrappers
    ):
        connection.execute_wrappers.append(_guard_sql)


def _request_started(sender, **kwargs):
    # ASGIHandler allocates a fresh ThreadSensitiveContext per request.
    # The signal runs on its sync thread. The context object is shared with
    # the view even though changes to individual ContextVars wouldn't be.
    context = SyncToAsync.thread_sensitive_context.get(None)
    if context is not None:
        # An outer user context can outlive a request. Respect any
        # existing thread-bound transaction and restore affinity on exit.
        wrappers = connections.all(initialized_only=True)
        if any(c.in_atomic_block or (c.connection is not None and not c.autocommit) for c in wrappers):
            return
        if not getattr(context, "_bolt_django_request", 0):
            context._bolt_orm_affinity = _Affinity()
        context._bolt_django_request = getattr(context, "_bolt_django_request", 0) + 1
        for connection in wrappers:
            _guard_connection(sender, connection)


def _request_finished(sender, **kwargs):
    context = SyncToAsync.thread_sensitive_context.get(None)
    if not getattr(context, "_bolt_django_request", 0):
        return
    context._bolt_django_request -= 1
    if not context._bolt_django_request:
        del context._bolt_django_request
        del context._bolt_orm_affinity
        for connection in connections.all(initialized_only=True):
            if _guard_sql in connection.execute_wrappers:
                connection.execute_wrappers.remove(_guard_sql)


def install() -> None:
    global installed
    installed = True
    concurrency._standalone_orm = True
    request_started.connect(_request_started, sender=ASGIHandler, dispatch_uid="django_bolt.orm.asgi")
    request_finished.connect(_request_finished, sender=ASGIHandler, dispatch_uid="django_bolt.orm.asgi_finished")
    connection_created.connect(_guard_connection, dispatch_uid="django_bolt.orm.guard")


def scheduler(loop: asyncio.AbstractEventLoop):
    """Deliver replies from the shared reactor, including cancellation races."""

    def schedule(*args):
        try:
            loop.call_soon_threadsafe(*args)
        except RuntimeError:
            # Closing a link stops libpq, but an already decoded result
            # or a completed cancellation may still be en route to Python.
            if not loop.is_closed():
                raise

    return schedule


class LoopPools:
    """Keep pools local to their loop, with no process-wide reference to a closed loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.pid = os.getpid()
        self.pools: dict[Any, Any] = {}
        # asyncio.run() cancels pending tasks before shutting down the loop.
        # Don't retain the first request's context for the life of the server.
        self.task = loop.create_task(self._shutdown(), context=contextvars.Context(), name="django-bolt-orm")

    async def _shutdown(self):
        try:
            await asyncio.Future()
        finally:
            self.close()

    def close(self):
        if self.pid != os.getpid():
            return
        for pool in self.pools.values():
            if pool is not None:
                pool.close()
                # Outstanding cursor CLOSE commands have no waiting task.
                # Their callbacks cannot release the slot after loop teardown.
                for link in list(pool.links):
                    pool.fail(link)
        self.pools.clear()


def pools_for(loop: Any) -> dict:
    state = getattr(loop, "_django_bolt_orm", None)
    if state is None or state.pid != os.getpid() or state.task.done():
        loop._django_bolt_orm = state = LoopPools(loop)
    return state.pools


def close_loop_connections() -> None:
    """Release standalone pools before manually closing a loop with no requests in flight."""
    loop = asyncio.get_running_loop()
    state = getattr(loop, "_django_bolt_orm", None)
    if state is not None and state.pid == os.getpid():
        del loop._django_bolt_orm
        state.close()
        state.task.cancel()
