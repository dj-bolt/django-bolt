"""Lifecycle and request affinity for Django applications on ordinary asyncio loops."""

from __future__ import annotations

import asyncio
import contextvars
import os
import threading
import weakref
from collections import deque
from contextlib import contextmanager
from functools import wraps
from types import FunctionType
from typing import Any

from asgiref import local
from asgiref.sync import AsyncToSync, SyncToAsync
from django.core.handlers.asgi import ASGIHandler
from django.core.signals import request_finished, request_started
from django.db import NotSupportedError, connections
from django.db.backends.utils import CursorWrapper

from . import _core, async_orm, concurrency
from ._orm_hooks import constants, original

installed = False


# A cursor can outlive the request or come from a prewarmed executor.
# Check it at execution even when a task already holds the Django wrapper.
_execute = original(CursorWrapper, "_execute_with_wrappers")
_callproc = original(CursorWrapper, "callproc")
_guard_lock = threading.Lock()
_guard_enabled = False
_leases = 0


@wraps(_execute)
def _execute_with_wrappers(self, sql, params, many, executor):
    # Bolt also uses CursorWrapper for instrumentation. The inner cursor
    # distinguishes the leased statement from another PostgreSQL session.
    if (
        concurrency._atomic.get() is not None
        and not isinstance(self.cursor, async_orm._Statement)
        and self.db.alias in connections
    ):
        concurrency._reject_thread_query()
    return _execute(self, sql, params, many, executor)


@wraps(_callproc)
def _guarded_callproc(self, procname, params=None, kparams=None):
    if concurrency._atomic.get() is not None and self.db.alias in connections:
        concurrency._reject_thread_query()
    return _callproc(self, procname, params, kparams)


_CURSOR_HOOKS = (
    ("_execute_with_wrappers", _execute, _execute_with_wrappers),
    ("callproc", _callproc, _guarded_callproc),
)


def _set_guard(enabled):
    methods = vars(CursorWrapper)
    if enabled:
        # Check both methods before changing either one.
        for name, base, guarded in _CURSOR_HOOKS:
            current = methods.get(name)
            if current is not base and current is not guarded:
                return False
    for name, base, guarded in _CURSOR_HOOKS:
        if enabled and methods.get(name) is base:
            setattr(CursorWrapper, name, guarded)
        elif not enabled and methods.get(name) is guarded:
            setattr(CursorWrapper, name, base)
    return True


def configure_transactions(enabled):
    global _guard_enabled
    with _guard_lock:
        _guard_enabled = enabled
        _set_guard(enabled or _leases > 0)


@contextmanager
def guard_transaction():
    """Keep the worker guard installed if settings change during a lease."""
    global _leases
    with _guard_lock:
        if not _set_guard(True):
            raise NotSupportedError("async_orm.atomic() requires Django's standard cursor methods.")
        _leases += 1
    try:
        yield
    finally:
        with _guard_lock:
            _leases -= 1
            if not _guard_enabled and not _leases:
                _set_guard(False)


def _empty_executor_context():
    """Recognize an untouched asgiref Local without taking its process-wide lock.

    Never interpret a stored value. Only asgiref knows whether it belongs to
    the calling thread. Other storage layouts always use its normal lookup.
    """
    executors = AsyncToSync.executors
    if type(executors) is not getattr(local, "_DefaultLocal", None):
        return None
    attrs = vars(executors)
    storage = attrs.get("_storage")
    if type(storage) is not getattr(local, "_CVar", None):
        return None
    state = vars(storage)
    data = state.get("_data")
    if type(data) is not contextvars.ContextVar:
        return None

    checks = [
        constants(vars(AsyncToSync), executors=executors),
        constants(vars(local.Local), ("current", "_storage", "__getattribute__")),
        constants(attrs, ("current",), _storage=storage),
        constants(state, ("current", "_storage"), _data=data),
    ]
    for cls, slot, names in (
        (type(executors), "_storage", ("__getattr__",)),
        (type(storage), "_data", ("__getattr__", "_storage")),
    ):
        methods = {name: vars(cls).get(name) for name in names}
        if any(type(fn) is not FunctionType or fn.__globals__ is not vars(local) for fn in methods.values()):
            return None
        checks.append(constants(vars(cls), ("current", slot, "__getattribute__"), **methods))
    unchanged = _core._OrmGuard(tuple(checks)).unchanged
    missing = object()

    def empty():
        return data.get(missing) is missing and unchanged() and vars(executors) is attrs and vars(storage) is state

    return empty


_empty_executor = _empty_executor_context()


def has_executor() -> bool:
    if _empty_executor is not None and _empty_executor():
        return False
    return getattr(AsyncToSync.executors, "current", None) is not None


class _Affinity:
    """Track the connection state on one serial asgiref executor."""

    __slots__ = ("busy", "pending")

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
            self.owner.busy = any(_needs_connection(db) for db in connections.all(initialized_only=True))


# Plain asyncio uses one asgiref executor. An ASGI request has its own.
_default_affinity = _Affinity()


def affinity(context):
    return _default_affinity if context is None else context._bolt_orm_affinity


def _needs_connection(db):
    return (
        db.in_atomic_block
        or db.needs_rollback
        or (db.connection is not None and not db.autocommit)
        or db.force_debug_cursor
        or bool(db.execute_wrappers)
    )


def _request_started(sender, **kwargs):
    # ASGIHandler allocates a fresh ThreadSensitiveContext per request.
    # The signal runs on its sync thread. The context object is shared with
    # the view even though changes to individual ContextVars wouldn't be.
    context = SyncToAsync.thread_sensitive_context.get(None)
    if context is not None:
        # An outer user context can outlive a request. Respect any
        # existing transaction or execute wrapper for the whole request.
        wrappers = connections.all(initialized_only=True)
        if not getattr(context, "_bolt_django_request", 0):
            if any(_needs_connection(db) for db in wrappers):
                return
            context._bolt_orm_affinity = _Affinity()
        context._bolt_django_request = getattr(context, "_bolt_django_request", 0) + 1


def _request_finished(sender, **kwargs):
    context = SyncToAsync.thread_sensitive_context.get(None)
    if not getattr(context, "_bolt_django_request", 0):
        return
    context._bolt_django_request -= 1
    if not context._bolt_django_request:
        del context._bolt_django_request
        del context._bolt_orm_affinity


def install() -> None:
    global installed
    installed = True
    concurrency._standalone_orm = True
    request_started.connect(_request_started, sender=ASGIHandler, dispatch_uid="django_bolt.orm.asgi")
    request_finished.connect(_request_finished, sender=ASGIHandler, dispatch_uid="django_bolt.orm.asgi_finished")


def _make_scheduler(loop: asyncio.AbstractEventLoop):
    """Deliver replies from the shared reactor, including cancellation races."""

    # The reactor and the cancel thread can both post replies. Detach
    # the batch before processing it so new replies get the next turn.
    lock = threading.Lock()
    pending = None

    def deliver(batch):
        nonlocal pending
        with lock:
            pending = None
        for callback, token, result, service in batch:
            try:
                callback(token, result, service)
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException as exc:
                # As in asyncio.Handle, cancellation or an error in one
                # callback must not strand the following replies.
                loop.call_exception_handler({"message": "Error delivering a PostgreSQL reply", "exception": exc})

    def schedule(*reply):
        nonlocal pending
        with lock:
            if pending is not None and (batch := pending()) is not None:
                batch.append(reply)
                return
            batch = deque((reply,))
            # Only the loop handle owns the replies. A closed loop can
            # drop the handle without a cycle through the native connection.
            pending = weakref.ref(batch)
        try:
            loop.call_soon_threadsafe(deliver, batch)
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
        self.schedule = _make_scheduler(loop)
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


def _state_for(loop: Any) -> LoopPools:
    state = getattr(loop, "_django_bolt_orm", None)
    if state is None or state.pid != os.getpid() or state.task.done():
        loop._django_bolt_orm = state = LoopPools(loop)
    return state


def pools_for(loop: Any) -> dict:
    return _state_for(loop).pools


def scheduler(loop: asyncio.AbstractEventLoop):
    return _state_for(loop).schedule


def close_loop_connections() -> None:
    """Release standalone pools before manually closing a loop with no requests in flight."""
    loop = asyncio.get_running_loop()
    state = getattr(loop, "_django_bolt_orm", None)
    if state is not None and state.pid == os.getpid():
        del loop._django_bolt_orm
        state.close()
        state.task.cancel()
