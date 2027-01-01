"""The async ORM reads on the event loop, against a real PostgreSQL database.

With ``BOLT_ASYNC_ORM_ON_LOOP``, ``async for`` over a QuerySet and ``aget()``
send their query from the event loop of the worker. No thread runs the query.
Django builds the SQL and builds the rows, so each result must equal the
result of the sync ORM.

Each test adds one database to Django: a new PostgreSQL database with the
tables of the test models. ``default`` stays the SQLite database.

Set ``DJANGO_BOLT_TEST_POSTGRES_DSN`` to run them. Without the variable, they skip.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import msgspec
import psycopg
import pytest
import sentry_sdk
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import DataError, OperationalError, ProgrammingError, connections, models, transaction
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models import Avg, Count, Func, IntegerField, Max, Min, QuerySet, Sum
from django.db.models.expressions import RawSQL
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init
from django.db.models.sql import UpdateQuery
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.deprecation import MiddlewareMixin
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.transport import Transport

from django_bolt import (
    BoltAPI,
    LimitOffsetPagination,
    Request,
    _orm_native,
    _orm_resolved,
    _orm_writes,
    async_orm,
    concurrency,
    paginate,
)
from django_bolt._orm_eligibility import can_bind
from django_bolt.auth import IsAuthenticated, JWTAuthentication
from django_bolt.auth.jwt_utils import create_jwt_for_user
from django_bolt.db import fetch_all
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.queries import primary_key_reader
from django_bolt.serializers import Serializer, computed_field, field_validator
from django_bolt.testing import TestClient
from tests.test_debug_toolbar_integration import TOOLBAR, toolbar_settings  # noqa: F401 - a fixture
from tests.test_models import Author, BlogPost, Tag, User, UserProfile
from tests.thread_pools import shutdown_closing_connections

from .test_dead_connection_recovery_server_integration import backend_pids, terminate_backends

POSTGIS = os.environ.get("DJANGO_BOLT_TEST_POSTGIS") == "1"
if POSTGIS:
    # Only the PostGIS tests need the GDAL and GEOS libraries.
    from django.contrib.gis.db.backends.postgis.adapter import PostGISAdapter
    from django.contrib.gis.db.models import PointField
    from django.contrib.gis.db.models.functions import Distance
    from django.contrib.gis.geos import Point
    from django.contrib.gis.measure import D

pytestmark = pytest.mark.postgres

# The alias of the PostgreSQL database of the running test. ``loop_db`` sets it.
ALIAS = ""
ORM_THREAD = "bolt_orm"


class ThreadNameField(models.CharField):
    """A field that reads as the name of the thread that built its row."""

    def from_db_value(self, value: Any, expression: Any, connection: Any) -> str:
        return threading.current_thread().name


class LoopProbe(models.Model):
    label = models.CharField(max_length=50)
    built_on = ThreadNameField(max_length=50, default="")

    class Meta:
        app_label = "django_bolt"


MODELS = (Author, Tag, BlogPost, LoopProbe)


class ProbeItem(msgspec.Struct):
    label: str
    built_on: str


class ProbeRenamed(msgspec.Struct):
    label: str = msgspec.field(name="Label")
    built_on: str = msgspec.field(name="builtOn")


class AuthorItem(msgspec.Struct):
    name: str


class PostWithAuthor(msgspec.Struct):
    title: str
    author: AuthorItem


class ProbeSerializer(Serializer):
    label: str
    built_on: str


class ProbeWithQueryingValidator(Serializer):
    """A Serializer whose validator reads the database, as one that checks a value against a table."""

    label: str
    built_on: str

    @field_validator("label")
    def label_is_known(cls, value: str) -> str:  # noqa: N805
        assert Author.objects.using(ALIAS).filter(name="Ada").exists()
        return value


class ProbeWithComputedField(Serializer):
    label: str
    built_on: str

    @computed_field
    def shout(self) -> str:
        return self.label.upper()


FAR_FUTURE = datetime(2999, 1, 1, tzinfo=UTC)

# More than the socket buffers of a slow link hold, so one send or one read cannot move the data.
LARGE_STATEMENT = 12_000_000
# name -> how many times each row repeats its text: a result of 0.4 MB, which
# the server sends at one time, and a result of 11 MB.
RESULT_SIZES = {"one-burst": 2_000, "many-buffers": 50_000}

# Functions of the test database: an error with each field that a client can read, and a notice.
DATABASE_FUNCTIONS = (
    """
    CREATE FUNCTION bolt_fail() RETURNS integer AS $$
    BEGIN
        RAISE EXCEPTION 'custom failure' USING ERRCODE = '22B99', DETAIL = 'the detail', HINT = 'the hint';
    END $$ LANGUAGE plpgsql
    """,
    """
    CREATE FUNCTION bolt_notice() RETURNS integer AS $$
    BEGIN
        RAISE NOTICE 'a notice from the server';
        RETURN 7;
    END $$ LANGUAGE plpgsql
    """,
)


class LoopDb(NamedTuple):
    params: dict[str, Any]
    application_name: str

    def wait_for_backends(self, count: int) -> None:
        """Wait until the server has ``count`` connections with the name of this database."""
        deadline = time.monotonic() + 10
        while len(pids := backend_pids(self.params, self.application_name)) != count:
            assert time.monotonic() < deadline, f"{len(pids)} backends, expected {count}"
            time.sleep(0.02)


def _seed() -> None:
    ada = Author.objects.using(ALIAS).create(name="Ada", email="ada@example.com")
    bob = Author.objects.using(ALIAS).create(name="Bob", email="bob@example.com")
    Author.objects.using(ALIAS).create(name="Cy", email="cy@example.com")
    tags = [Tag.objects.using(ALIAS).create(name=name) for name in ("rust", "django")]
    # More rows than ``get`` reads before it reports that there are too many.
    Tag.objects.using(ALIAS).bulk_create([Tag(name=f"unused-{number}") for number in range(25)])
    for title, author, published in (("Loops", ada, True), ("Lanes", ada, False), ("Pools", bob, True)):
        post = BlogPost.objects.using(ALIAS).create(title=title, content="text", author=author, published=published)
        post.tags.set(tags if published else tags[:1])
    LoopProbe.objects.using(ALIAS).create(label="a")
    LoopProbe.objects.using(ALIAS).create(label="b")


def _close_orm_threads() -> None:
    """Drain only the executor that the test fixture owns."""
    pool = concurrency._orm_executor
    if pool is not None:
        concurrency._orm_executor = None
        shutdown_closing_connections(pool)


def _add_database(postgres_database, monkeypatch, django_db_blocker, options: dict[str, Any]) -> Any:
    """Add a PostgreSQL database to Django, with the tables and the rows of the tests.

    Each test gets a new alias. The threads of the framework live longer than
    a test, and each keeps its connection wrapper for an alias. With one alias
    for all tests, such a wrapper would name the database of an earlier test.
    """
    monkeypatch.setattr(sys.modules[__name__], "ALIAS", f"loopdb_{secrets.token_hex(4)}")
    application_name = f"bolt-loop-{secrets.token_hex(4)}"
    database = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": postgres_database["dbname"],
        "USER": postgres_database.get("user", ""),
        "PASSWORD": postgres_database.get("password", ""),
        "HOST": postgres_database.get("host", ""),
        "PORT": postgres_database.get("port", ""),
        "OPTIONS": {"application_name": application_name, **options},
    }
    configured = connections.configure_settings({"default": connections.settings["default"], ALIAS: database})
    monkeypatch.setitem(connections.settings, ALIAS, configured[ALIAS])
    # The process has one ORM pool, and the first use sets its size from the databases: 4 threads with this
    # database, 1 thread with only SQLite. The test thus gets a pool of its own. The pool of the other tests
    # comes back after the test.
    monkeypatch.setattr(concurrency, "_orm_executor", None)
    with django_db_blocker.unblock():
        try:
            with connections[ALIAS].schema_editor() as editor:
                for model in MODELS:
                    editor.create_model(model)
            with connections[ALIAS].cursor() as cursor:
                for function in DATABASE_FUNCTIONS:
                    cursor.execute(function)
            _seed()
            yield LoopDb(postgres_database, application_name)
        finally:
            try:
                _close_orm_threads()
            finally:
                connections[ALIAS].close()
                # With ``OPTIONS["pool"]``, Django keeps a connection pool for the alias.
                connections[ALIAS].close_pool()
                del connections[ALIAS]


@pytest.fixture
def loop_db(postgres_database, monkeypatch, django_db_blocker):
    yield from _add_database(postgres_database, monkeypatch, django_db_blocker, {})


class _SlowLink:
    """A relay to the database that moves 16 KB in each millisecond.

    On the loopback interface, the server reads a statement as fast as the
    client sends it, and the client reads a result as fast as the server sends
    it. Behind this relay, the socket of the client fills during a large
    statement, and a large result comes in many small parts.
    """

    CHUNK = 16 * 1024

    def __init__(self, params: dict[str, Any], connect_seconds: float = 0.0) -> None:
        # Each new connection waits this long before it reaches the database.
        self.connect_seconds = connect_seconds
        host = params.get("host") or "/var/run/postgresql"
        port = int(params.get("port") or 5432)
        # libpq reads a host that starts with a slash as the directory of a Unix socket.
        self.target: Any = f"{host}/.s.PGSQL.{port}" if host.startswith("/") else (host, port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        # ``accept`` must return so that its thread can see ``closed``.
        self.listener.settimeout(0.05)
        self.closed = False
        self.port = self.listener.getsockname()[1]
        self.sockets: list[socket.socket] = []
        self.lock = threading.Lock()
        # With a list here, the relay records each part that it moves: the side that sent it, and the bytes.
        self.traffic: list[tuple[str, bytes]] | None = None
        self.threads = [threading.Thread(target=self._accept, daemon=True)]
        self.threads[0].start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                client, _address = self.listener.accept()
            except TimeoutError:
                continue
            client.settimeout(None)
            time.sleep(self.connect_seconds)
            family = socket.AF_UNIX if isinstance(self.target, str) else socket.AF_INET
            server = socket.socket(family, socket.SOCK_STREAM)
            server.connect(self.target)
            pumps = [
                threading.Thread(target=self._pump, args=(client, server, "client"), daemon=True),
                threading.Thread(target=self._pump, args=(server, client, "server"), daemon=True),
            ]
            with self.lock:
                self.sockets += [client, server]
                self.threads += pumps
            for pump in pumps:
                pump.start()

    def _pump(self, source: socket.socket, sink: socket.socket, side: str) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(self.CHUNK):
                if self.traffic is not None:
                    with self.lock:
                        self.traffic.append((side, data))
                sink.sendall(data)
                time.sleep(0.001)
        # The other side must see the end of the data.
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self.closed = True
        # The accept thread is first. After it ends, no new socket and no new thread can come.
        self.threads[0].join(timeout=10)
        self.listener.close()
        for link in self.sockets:
            with contextlib.suppress(OSError):
                link.shutdown(socket.SHUT_RDWR)
        for thread in self.threads:
            thread.join(timeout=10)
        for link in self.sockets:
            link.close()


@contextlib.contextmanager
def _setting_on(postgres_database, monkeypatch, django_db_blocker, options: dict[str, Any]) -> Any:
    """Add the database, with ``options`` in its ``OPTIONS``, and turn the setting on for the servers of the test."""
    for database in _add_database(postgres_database, monkeypatch, django_db_blocker, options):
        try:
            with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True):
                yield database
        finally:
            # A server that starts with the setting off gives Django its own methods back.
            concurrency.check_pool_environment()


@pytest.fixture
def on_loop(request, postgres_database, monkeypatch, django_db_blocker):
    """The database of the test, with the setting on. An indirect parameter gives the ``OPTIONS`` of the database."""
    options = getattr(request, "param", {})
    with _setting_on(postgres_database, monkeypatch, django_db_blocker, options) as database:
        yield database


@pytest.fixture
def on_loop_through_a_slow_link(request, postgres_database, monkeypatch, django_db_blocker):
    """``on_loop``, with the database behind a ``_SlowLink``. An indirect parameter gives its connect time."""
    link = _SlowLink(postgres_database, getattr(request, "param", 0.0))
    behind = {**postgres_database, "host": "127.0.0.1", "port": str(link.port)}
    try:
        with _setting_on(behind, monkeypatch, django_db_blocker, {}) as database:
            yield database
    finally:
        link.close()


@pytest.fixture
def recorded_link(postgres_database, monkeypatch, django_db_blocker):
    """``on_loop``, with the database behind a ``_SlowLink`` that records its traffic. Gives the relay."""
    link = _SlowLink(postgres_database)
    link.traffic = []
    behind = {**postgres_database, "host": "127.0.0.1", "port": str(link.port)}
    try:
        with _setting_on(behind, monkeypatch, django_db_blocker, {}):
            yield link
    finally:
        link.close()


def _with_the_setting_off(api: Callable[[], BoltAPI], path: str) -> Any:
    """The response of ``path`` from a server that reads on the ORM thread pool."""
    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=False), TestClient(api()) as client:
        return client.get(path).json()


def _post(post: BlogPost) -> dict[str, Any]:
    return {
        "id": post.id,
        "title": post.title,
        "published": post.published,
        "created_at": post.created_at.isoformat(),
        "author_id": post.author_id,
    }


def _posts() -> Any:
    return BlogPost.objects.using(ALIAS)


# name -> (the QuerySet, the plain form of one of its rows)
QUERIES: dict[str, tuple[Callable[[], Any], Callable[[Any], Any]]] = {
    "instances": (lambda: _posts().order_by("id"), _post),
    "select_related": (
        lambda: _posts().select_related("author").order_by("id"),
        # ``post.author`` must not query: the event loop refuses a sync query.
        lambda post: {**_post(post), "author": post.author.name},
    ),
    "filtered": (
        lambda: (
            _posts()
            .filter(published=True, author__name__startswith="A", created_at__lte=FAR_FUTURE, id__in=[1, 2, 3])
            .order_by("-id")[:2]
        ),
        _post,
    ),
    "deferred": (lambda: _posts().only("title").order_by("id"), lambda post: [post.id, post.title]),
    "values": (lambda: _posts().values("id", "title", "author__name").order_by("id"), dict),
    "values_list": (lambda: _posts().values_list("id", "title").order_by("id"), list),
    "flat": (lambda: _posts().values_list("title", flat=True).order_by("id"), str),
    "named": (lambda: _posts().values_list("id", "title", named=True).order_by("id"), lambda row: [row.id, row.title]),
    "annotated": (
        lambda: Author.objects.using(ALIAS).annotate(posts_count=Count("posts")).order_by("id"),
        lambda author: [author.name, author.posts_count],
    ),
    "union": (
        lambda: (
            _posts()
            .filter(published=True)
            .values_list("title", flat=True)
            .union(_posts().filter(author__name="Ada").values_list("title", flat=True))
            .order_by("title")
        ),
        str,
    ),
    "empty_in": (lambda: _posts().filter(id__in=[]), _post),
    "none": (lambda: _posts().none(), _post),
    # Django selects ``id`` to order the rows, and removes it from each row.
    "distinct_with_another_order": (lambda: _posts().values_list("title").order_by("id").distinct(), list),
    "datetimes": (lambda: _posts().values_list("created_at", flat=True).order_by("id"), lambda at: at.isoformat()),
}

# name -> (the QuerySet, the arguments of ``get``)
GETS: dict[str, tuple[Callable[[], Any], dict[str, Any]]] = {
    "one": (lambda: _posts().filter(published=False), {}),
    "by_arguments": (_posts, {"title": "Pools", "published": True}),
    "missing": (lambda: _posts().filter(title="No such post"), {}),
    "many": (lambda: _posts().filter(published=True), {}),
    "sliced": (lambda: _posts().order_by("id")[:1], {}),
    "too_many_to_count": (lambda: Tag.objects.using(ALIAS), {}),
    # ``get`` refuses arguments after a union.
    "union_with_arguments": (lambda: _posts().union(_posts()), {"title": "Pools"}),
    # A row lock needs a transaction.
    "locked": (lambda: _posts().select_for_update().filter(published=False), {}),
}


def _probes() -> Any:
    return LoopProbe.objects.using(ALIAS)


# name -> the QuerySet for ``first``, ``last`` and ``exists``
ONE_ROW_QUERIES: dict[str, Callable[[], Any]] = {
    "ordered": lambda: _posts().order_by("title"),
    # The model has a default order.
    "default_order": _posts,
    # The model has no default order, so ``first`` and ``last`` order by the primary key.
    "no_default_order": _probes,
    "no_rows": lambda: _posts().filter(title="No such post"),
    "values": lambda: _posts().order_by("id").values("id", "title"),
    "values_list": lambda: _posts().order_by("-id").values_list("title", flat=True),
    "distinct_with_another_order": lambda: _posts().values_list("title").order_by("id").distinct(),
    # ``last`` cannot reverse a slice.
    "sliced": lambda: _posts().order_by("id")[1:3],
    "slice_after_the_rows": lambda: _posts().order_by("id")[5:6],
    "empty_in": lambda: _posts().filter(id__in=[]),
    "none": lambda: _posts().none(),
    "union": lambda: _posts().filter(published=True).union(_posts().filter(published=False)).order_by("title"),
    # ``first`` and ``last`` refuse an aggregation with no order.
    "aggregation_with_no_order": lambda: Author.objects.using(ALIAS).values("name").annotate(Count("posts")),
    "distinct": lambda: _posts().order_by("published").values_list("published", flat=True).distinct(),
    # Direct many-to-many prefetches can run both queries on the loop.
    "prefetch": lambda: _posts().prefetch_related("tags").order_by("id"),
    # Django needs a connection to compile this QuerySet, so its query runs on the thread path.
    "needs_a_connection_to_compile": lambda: _probes().annotate(value=_OpensConnection()).filter(value=7),
}


# Name -> the QuerySet, and the arguments of ``aggregate``.
AGGREGATES: dict[str, Callable[[], tuple[Any, tuple[Any, ...], dict[str, Any]]]] = {
    "count": lambda: (_posts(), (), {"posts": Count("id")}),
    "positional": lambda: (_posts(), (Count("id"),), {}),
    "several": lambda: (_posts(), (), {"first": Min("title"), "last": Max("title"), "ids": Sum("id")}),
    "average": lambda: (_posts(), (), {"mean": Avg("author_id")}),
    "filtered": lambda: (_posts().filter(published=True), (), {"posts": Count("id")}),
    "no_rows": lambda: (_posts().filter(title="No such post"), (), {"total": Sum("id"), "posts": Count("id")}),
    "no_rows_with_a_default": lambda: (_posts().filter(title="No such post"), (), {"total": Sum("id", default=7)}),
    # Django sends no statement for a QuerySet that can match nothing.
    "empty_in": lambda: (_posts().filter(id__in=[]), (), {"total": Sum("id", default=7), "posts": Count("id")}),
    "none": lambda: (_posts().none(), (), {"posts": Count("id")}),
    # Django puts each of these QuerySets in a subquery.
    "sliced": lambda: (_posts().order_by("id")[:2], (), {"posts": Count("id")}),
    "distinct": lambda: (_posts().values("published").distinct(), (), {"kinds": Count("published")}),
    "over_an_annotation": lambda: (
        Author.objects.using(ALIAS).annotate(written=Count("posts")),
        (),
        {"most": Max("written")},
    ),
    "union": lambda: (
        _posts().filter(published=True).union(_posts().filter(published=False)),
        (),
        {"posts": Count("id")},
    ),
    "no_expression": lambda: (_posts(), (), {}),
    "prefetch": lambda: (_posts().prefetch_related("tags"), (), {"posts": Count("id")}),
    # Errors of Django, before the statement.
    "no_alias": lambda: (_posts(), (Count("id") + 1,), {}),
    "unknown_field": lambda: (_posts(), (), {"total": Sum("no_such_field")}),
    "distinct_fields": lambda: (_posts().distinct("title"), (), {"posts": Count("id")}),
    # An error of the database.
    "division_by_zero": lambda: (_posts(), (), {"total": Sum(RawSQL("1 / (id - id)", []))}),
    # Django needs a connection to compile this QuerySet, so its query runs on the thread path.
    "needs_a_connection_to_compile": lambda: (_probes().annotate(value=_OpensConnection()), (), {"most": Max("value")}),
}


def _aggregate_call(name: str, method: str) -> Callable[[], Any]:
    queryset, args, kwargs = AGGREGATES[name]()
    return lambda: getattr(queryset, method)(*args, **kwargs)


def _aggregate_outcome(error: Exception | None, result: dict[str, Any] | None) -> Any:
    """The result of ``aggregate`` with the type of each value, or the error of the call."""
    if error is not None:
        return {"error": type(error).__qualname__, "message": str(error)}
    return {name: repr(value) for name, value in result.items()}


def _one_row_outcome(call: Callable[[], Any]) -> Any:
    """The plain form of a row, or of the error of the call."""
    try:
        row = call()
    except Exception as error:
        return {"error": type(error).__qualname__, "message": str(error)}
    if isinstance(row, models.Model):
        return {"model": type(row).__name__, "pk": row.pk}
    return _as_json(row)


async def _one_row_outcome_async(call: Callable[[], Any]) -> Any:
    try:
        row = await call()
    except Exception as error:
        return {"error": type(error).__qualname__, "message": str(error)}
    if isinstance(row, models.Model):
        return {"model": type(row).__name__, "pk": row.pk}
    return row


def _get_outcome(error: Exception | None, post: BlogPost | None) -> dict[str, Any]:
    if error is not None:
        return {"error": type(error).__qualname__, "message": str(error)}
    return {"title": post.title}


def _probe_with_backend_pid() -> Any:
    """A QuerySet with a default order, so ``get`` must drop the order."""
    return LoopProbe.objects.using(ALIAS).annotate(pid=RawSQL("pg_backend_pid()", [])).order_by("-label")


async def _backend_pid(nap: float = 0.05) -> int:
    probe = await (
        LoopProbe.objects.using(ALIAS)
        .annotate(pid=RawSQL("pg_backend_pid()", []), nap=RawSQL("(SELECT 1 FROM pg_sleep(%s))", [nap]))
        .aget(label="a")
    )
    return probe.pid


def _large_values(size: str) -> Any:
    """27 rows, each with its name repeated."""
    return (
        Tag.objects.using(ALIAS)
        .annotate(big=RawSQL("repeat(name, %s)", [RESULT_SIZES[size]]))
        .values_list("big", flat=True)
        .order_by("id")
    )


def _digest(values: list[str]) -> dict[str, Any]:
    return {"rows": len(values), "sha256": hashlib.sha256("".join(values).encode()).hexdigest()}


# name -> a QuerySet that the database refuses
ERROR_QUERIES: dict[str, Callable[[], Any]] = {
    "cast": lambda: _probes().extra(where=["label::integer = 1"]),
    "syntax": lambda: _probes().extra(where=["no such syntax"]),
    # An SQLSTATE that psycopg has no class for, with a detail and a hint. Its first 2 characters give the class.
    "custom": lambda: _probes().annotate(value=RawSQL("bolt_fail()", [])),
}


def _error_outcome(error: Exception) -> dict[str, Any]:
    """What a caller can read from a database error: the Django error, and the psycopg error that it wraps."""
    cause = error.__cause__
    return {
        "module": type(error).__module__,
        "error": type(error).__qualname__,
        "message": str(error),
        "cause": type(cause).__qualname__,
        "sqlstate": cause.sqlstate,
        "severity": cause.diag.severity_nonlocalized,
        "primary": cause.diag.message_primary,
        "detail": cause.diag.message_detail,
        "hint": cause.diag.message_hint,
        "position": cause.diag.statement_position,
    }


# name -> a statement that is not one SELECT
STATEMENTS = {
    "copy": "COPY (SELECT 1) TO STDOUT",
    "no-rows": "DO $$ BEGIN END $$",
    "empty": "",
    "two": "SELECT 1; SELECT 2",
    "second-fails": "SELECT 1; SELECT 1 / 0",
}


class _ServerVersion(Func):
    """An expression that reads the server version when Django compiles it."""

    output_field = IntegerField()

    def as_sql(self, compiler: Any, connection: Any, **extra: Any) -> tuple[str, list[Any]]:
        return "%s", [connection.pg_version]


class _OpensConnection(Func):
    """An expression that needs an open connection of Django when Django compiles it."""

    output_field = IntegerField()

    def as_sql(self, compiler: Any, connection: Any, **extra: Any) -> tuple[str, list[Any]]:
        connection.ensure_connection()
        return "%s", [7]


class _PassMiddleware(MiddlewareMixin):
    pass


def _probe_threads_route(api: BoltAPI) -> None:
    @api.get("/threads")
    async def threads():
        probes = LoopProbe.objects.using(ALIAS)
        return {
            "handler": threading.current_thread().name,
            "async_for": [probe.built_on async for probe in probes.order_by("id")],
            "aget": (await probes.aget(label="a")).built_on,
        }

    @api.get("/first-and-last-threads")
    async def first_and_last_threads():
        probes = LoopProbe.objects.using(ALIAS)
        return {
            "handler": threading.current_thread().name,
            "afirst": (await probes.afirst()).built_on,
            "alast": (await probes.order_by("label").alast()).built_on,
        }


def _lane_api() -> BoltAPI:
    """The route runs behind Django middleware, so its request has a lane."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([_PassMiddleware])])
    _probe_threads_route(api)
    return api


async def _probe_threads_on_this_loop() -> list[str]:
    return [probe.built_on async for probe in LoopProbe.objects.using(ALIAS).order_by("id")]


def _returned_queryset_routes(api: BoltAPI) -> None:
    """Async handlers that return a QuerySet. Bolt reads the rows after the handler."""

    @api.get("/returned/struct")
    async def returned_struct() -> list[ProbeItem]:
        return _probes().order_by("id")

    @api.get("/returned/renamed")
    async def returned_renamed() -> list[ProbeRenamed]:
        return _probes().order_by("id")

    @api.get("/returned/nested")
    async def returned_nested() -> list[PostWithAuthor]:
        return _posts().order_by("id")

    @api.get("/returned/serializer")
    async def returned_serializer() -> list[ProbeSerializer]:
        return _probes().order_by("id")

    @api.get("/returned/validator-sync")
    def returned_validator_sync() -> list[ProbeWithQueryingValidator]:
        return _probes().order_by("id")

    @api.get("/returned/computed")
    async def returned_computed() -> list[ProbeWithComputedField]:
        return _probes().order_by("id")

    @api.get("/returned/values")
    async def returned_values():
        return _probes().order_by("id").values("label", "built_on")

    @api.get("/returned/no-rows")
    async def returned_no_rows() -> list[ProbeItem]:
        return _probes().filter(label="no such label")

    @api.get("/returned/unknown-field")
    async def returned_unknown_field() -> list[PostWithAuthor]:
        # ``LoopProbe`` has no ``title`` and no ``author``.
        return _probes()


RETURNED = ("struct", "renamed", "nested", "serializer", "computed", "values", "no-rows", "unknown-field")


def _skip_the_query(execute: Any, sql: str, params: Any, many: bool, context: Any) -> None:
    """A wrapper that does not call ``execute``."""


# The calls of the methods that the classes of ``_own_method_class`` replace.
own_method_calls: list[str] = []


def _own_method_class(method: str) -> type[QuerySet]:
    """A QuerySet class with its own ``method``, as a cache library or a soft-delete library has."""

    def recorded(self: QuerySet, *args: Any, **kwargs: Any) -> Any:
        result = getattr(QuerySet, method)(self, *args, **kwargs)
        # The lines after the call of Django are part of the method too.
        own_method_calls.append(method)
        return result

    return type("OwnMethodQuerySet", (QuerySet,), {method: recorded})


class _OrderFromTheDatabase(QuerySet):
    """A QuerySet class whose ``order_by`` queries, as for an order that the database holds."""

    def order_by(self, *field_names: str) -> QuerySet:
        assert Author.objects.using(ALIAS).filter(name="Bob").exists()
        return super().order_by(*field_names)


# The async call -> the name of the author that it gives.
ORDER_HOOK_READS: dict[str, Callable[[QuerySet], Any]] = {
    "afirst": lambda authors: authors.afirst(),
    "alast": lambda authors: authors.alast(),
    "aget": lambda authors: authors.aget(name="Bob"),
}


# The sync method that a class replaces -> the async call that runs it with the setting off.
OWN_METHODS: dict[str, Callable[[QuerySet], Any]] = {
    "_fetch_all": lambda authors: _names(authors),
    "get": lambda authors: authors.aget(),
    "first": lambda authors: authors.afirst(),
    "earliest": lambda authors: authors.aearliest("id"),
    "latest": lambda authors: authors.alatest("id"),
    "contains": lambda authors: authors.acontains(Author(pk=1)),
    "in_bulk": lambda authors: authors.ain_bulk(),
    "last": lambda authors: authors.alast(),
    "exists": lambda authors: authors.aexists(),
    "exists_with_rows": lambda authors: _exists_with_rows(authors),
    "count": lambda authors: authors.acount(),
    "aggregate": lambda authors: authors.aaggregate(authors=Count("id")),
}


async def _names(authors: QuerySet) -> list[str]:
    return [author.name async for author in authors]


async def _exists_with_rows(authors: QuerySet) -> bool:
    assert await _names(authors) == ["Ada"]
    return await authors.aexists()


class QueryingIterable(ModelIterable):
    """An iterable class that sends one more query, as django-polymorphic does for the real class of each row."""

    def __iter__(self) -> Any:
        names = dict(Author.objects.using(self.queryset.db).values_list("id", "name"))
        for author in super().__iter__():
            author.looked_up = names[author.id]
            yield author


class CloningIterable(ModelIterable):
    """An iterable class that reads a filtered copy of its own QuerySet."""

    def __iter__(self) -> Any:
        authors = list(super().__iter__())
        others = self.queryset.filter(name="Bob")
        others._iterable_class = ModelIterable
        names = [author.name for author in others]
        for author in authors:
            author.looked_up = names
            yield author


ITERABLE_CLASSES = {"querying": QueryingIterable, "cloning": CloningIterable}


class _AnotherDatabaseForEachCall:
    """A database router, as one that spreads the reads over replicas: each call can give another database."""

    calls = 0

    def db_for_read(self, model: Any, **hints: Any) -> str | None:
        if model is not LoopProbe:
            return None
        type(self).calls += 1
        # ``default`` is the SQLite database, which has no table of this model.
        return ALIAS if type(self).calls == 1 else "default"


class _RouterThatQueries:
    """A database router that reads the database to choose it, as one that reads a table of tenants."""

    def db_for_read(self, model: Any, **hints: Any) -> str | None:
        if model is not LoopProbe:
            return None
        assert Author.objects.using(ALIAS).filter(name="Ada").exists()
        return ALIAS


async def _reads_of_the_probes() -> dict[str, Any]:
    """One read of each kind, with no ``using()``: the database router gives the database."""
    probes = LoopProbe.objects.order_by("id")
    return {
        "labels": [probe.label async for probe in probes],
        "get": (await LoopProbe.objects.aget(label="a")).label,
        "first": (await LoopProbe.objects.order_by("id").afirst()).label,
        "exists": await LoopProbe.objects.aexists(),
        "count": await LoopProbe.objects.acount(),
        "aggregate": await LoopProbe.objects.aaggregate(probes=Count("id")),
    }


def _api() -> BoltAPI:
    api = BoltAPI()
    _probe_threads_route(api)
    _returned_queryset_routes(api)

    @api.get("/order-hook/{read}")
    async def order_hook(read: str):
        author = await ORDER_HOOK_READS[read](_OrderFromTheDatabase(model=Author, using=ALIAS))
        return {"name": author.name}

    @api.get("/iterator-before-a-wrapper")
    async def iterator_before_a_wrapper():
        def passes(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            return execute(sql, params, many, context)

        # No wrapper is on the connection when the iterator is made.
        iterator = aiter(LoopProbe.objects.using(ALIAS).order_by("id"))
        with connections[ALIAS].execute_wrapper(passes):
            return {"built_on": [probe.built_on async for probe in iterator]}

    @api.get("/two-marked-reads")
    async def two_marked_reads():
        probes = LoopProbe.objects.using(ALIAS)
        slow = probes.annotate(mark=RawSQL("%s", ["first-statement"]), nap=RawSQL("(SELECT 1 FROM pg_sleep(0.3))", []))
        fast = probes.annotate(mark=RawSQL("%s", ["second-statement"]))
        first, second = await asyncio.gather(slow.aget(label="a"), fast.aget(label="a"))
        return [first.mark, second.mark]

    @api.get("/own-method/{method}")
    async def own_method(method: str):
        authors = _own_method_class(method.removesuffix("_with_rows"))(model=Author, using=ALIAS).filter(name="Ada")
        own_method_calls.clear()
        await OWN_METHODS[method](authors)
        return {"calls": own_method_calls}

    @api.get("/iterable-class/{name}")
    async def iterable_class(name: str):
        authors = Author.objects.using(ALIAS).filter(name="Ada")
        authors._iterable_class = ITERABLE_CLASSES[name]
        return [author.looked_up async for author in authors]

    @api.get("/thread-transaction")
    async def thread_transaction():
        def work() -> list[str]:
            with transaction.atomic(using=ALIAS):
                Author.objects.using(ALIAS).create(name="Uncommitted", email="new@example.com")
                # Sync code that calls async code, as a sync view that calls an async helper.
                names = async_to_sync(_names)(Author.objects.using(ALIAS).filter(name="Uncommitted"))
                transaction.set_rollback(True, using=ALIAS)
            return names

        return await sync_to_async(work)()

    @api.get("/returned-with-its-rows")
    async def returned_with_its_rows():
        probes = _probes().order_by("id").values("label")
        for row in [row async for row in probes]:
            row["label"] = row["label"].upper()
        return probes

    @api.get("/query-log-of-a-statement-with-no-sql")
    async def query_log_of_a_statement_with_no_sql():
        assert [name async for name in _ada()] == ["Ada"]
        try:
            # PostgreSQL text has no NUL character, so psycopg cannot build the statement.
            await Author.objects.using(ALIAS).filter(name="a\x00b").aexists()
        except Exception as error:
            return {"error": type(error).__qualname__, "sql": connections[ALIAS].queries[-1]["sql"]}
        return {"error": None}

    @api.get("/two-iterators")
    async def two_iterators():
        posts = _posts().order_by("id")
        # Two iterators of one QuerySet, made before one of them reads.
        first_iterator, second_iterator = posts.__aiter__(), posts.__aiter__()
        first = [post async for post in first_iterator]
        second = [post async for post in second_iterator]
        return {"rows": len(first), "same_objects": all(a is b for a, b in zip(first, second, strict=True))}

    @api.get("/routed")
    async def routed():
        _AnotherDatabaseForEachCall.calls = 0
        # ``DISTINCT ON`` is PostgreSQL SQL. The compiler of the SQLite database refuses it.
        probes = [probe async for probe in LoopProbe.objects.order_by("label").distinct("label")]
        return {"databases": [probe._state.db for probe in probes], "labels": [probe.label for probe in probes]}

    @api.get("/routed-by-a-query")
    async def routed_by_a_query():
        return await _reads_of_the_probes()

    @api.get("/count-of-rows-from-a-thread")
    async def count_of_rows_from_a_thread():
        authors = Author.objects.using(ALIAS).order_by("id")
        # The ORM pool reads the rows, so the event loop has no connection yet.
        rows = await concurrency.run_in_orm_executor(list, authors)
        return {"rows": len(rows), "count": await authors.acount()}

    @api.get("/nap/{milliseconds}")
    async def nap(milliseconds: int):
        return {"pid": await _backend_pid(nap=milliseconds / 1000)}

    @api.get("/cancel-request-that-does-not-end")
    async def cancel_request_that_does_not_end():
        # Open the one connection of the loop.
        before = await _backend_pid()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_backend_pid(nap=0.1), timeout=0.05)
        # The cancel request waits in the relay. The pool keeps the connection out of use for that time.
        after = await asyncio.wait_for(_backend_pid(), timeout=10)
        return {"same_connection": after == before}

    @api.get("/routed-count")
    async def routed_count():
        _AnotherDatabaseForEachCall.calls = 0
        return {"count": await LoopProbe.objects.acount()}

    @api.get("/slow-read-outcome")
    async def slow_read_outcome():
        try:
            return {"pid": await asyncio.wait_for(_backend_pid(nap=20), 30)}
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__}

    @api.get("/current-user")
    async def current_user():
        probe = await _probes().annotate(who=RawSQL("current_user", [])).aget(label="a")
        return {"who": probe.who}

    @api.get("/greedy-and-other")
    async def greedy_and_other():
        await _backend_pid(nap=0)
        order = []

        async def greedy() -> int:
            await _backend_pid(nap=0)
            order.append("first")
            # Check that the other read joined the queue before this task asks again.
            queued = async_orm.pool_stats(ALIAS)["queued"]
            await _backend_pid(nap=0)
            order.append("repeat")
            return queued

        async def other() -> None:
            await _backend_pid(nap=0)
            order.append("waiting")

        queued, _ = await asyncio.gather(greedy(), other())
        return {"queued": queued, "order": order}

    @api.get("/cancelled-open")
    async def cancelled_open():
        loop = asyncio.get_running_loop()
        connected = asyncio.Event()
        resume = threading.Event()

        def hold_open(sender, connection, **kwargs):
            if connection.alias == ALIAS:
                loop.call_soon_threadsafe(connected.set)
                if not resume.wait(10):
                    raise TimeoutError("The read did not release the connection worker")

        connection_created.connect(hold_open)
        try:
            opening = asyncio.create_task(_backend_pid(nap=0))
            try:
                await asyncio.wait_for(connected.wait(), timeout=5)
            finally:
                opening.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await opening
        finally:
            connection_created.disconnect(hold_open)
            resume.set()
        return {"cancelled": opening.cancelled(), "after": [name async for name in _ada()]}

    @api.get("/compiled/{name}")
    async def compiled(name: str):
        expression = {"server_version": _ServerVersion, "opens_connection": _OpensConnection}[name]
        probe = await LoopProbe.objects.using(ALIAS).annotate(value=expression()).aget(label="a")
        return {"handler": threading.current_thread().name, "built_on": probe.built_on, "value": probe.value}

    @api.get("/rows/{name}")
    async def rows(name: str):
        queryset, plain = QUERIES[name]
        return [plain(row) async for row in queryset()]

    @api.get("/get/{name}")
    async def get(name: str):
        queryset, arguments = GETS[name]
        try:
            post = await queryset().aget(**arguments)
        except Exception as error:
            return _get_outcome(error, None)
        return _get_outcome(None, post)

    @api.get("/get-backend-pid")
    async def get_backend_pid():
        return {"pid": (await _probe_with_backend_pid().aget(label="a")).pid}

    @api.get("/first/{name}")
    async def first(name: str):
        return {"outcome": await _one_row_outcome_async(ONE_ROW_QUERIES[name]().afirst)}

    @api.get("/last/{name}")
    async def last(name: str):
        return {"outcome": await _one_row_outcome_async(ONE_ROW_QUERIES[name]().alast)}

    @api.get("/exists/{name}")
    async def exists(name: str):
        return {"outcome": await _one_row_outcome_async(ONE_ROW_QUERIES[name]().aexists)}

    @api.get("/count/{name}")
    async def count(name: str):
        return {"outcome": await _one_row_outcome_async(ONE_ROW_QUERIES[name]().acount)}

    @api.get("/aggregate/{name}")
    async def aggregate(name: str):
        try:
            result = await _aggregate_call(name, "aaggregate")()
        except Exception as error:
            return {"outcome": _aggregate_outcome(error, None)}
        return {"outcome": _aggregate_outcome(None, result)}

    @api.get("/authors-after/{offset}")
    @paginate(LimitOffsetPagination)
    async def authors_after(request, offset: int):
        return Author.objects.using(ALIAS).order_by("id")

    @api.get("/cached")
    async def cached():
        posts = _posts().filter(published=True).order_by("id")
        rows = [post async for post in posts]
        # The QuerySet has its rows now. Django answers ``exists`` and ``first`` from the rows, with no query.
        # ``last`` reverses the QuerySet, which gives a new QuerySet and a new query.
        last = await posts.alast()
        probes = _probes().filter(label="b")
        assert [probe.label async for probe in probes] == ["b"]
        await _probes().filter(label="b").adelete()
        return {
            # The row is gone from the table, and the QuerySet still has it.
            "exists": await probes.aexists(),
            "count": await probes.acount(),
            "first_is_cached": await posts.afirst() is rows[0],
            "last_is_cached": last is rows[-1],
            "last_is_the_last_row": last.pk == rows[-1].pk,
        }

    @api.get("/query-log")
    async def query_log():
        names = [name async for name in _ada()]
        # The connection wrapper of this thread has the log, as ``connection.queries`` in a Django view.
        queries = connections[ALIAS].queries
        return {
            "handler": threading.current_thread().name,
            "names": names,
            "sql": queries[-1]["sql"],
            "has_time": float(queries[-1]["time"]) >= 0,
        }

    @api.get("/wrapped")
    async def wrapped():
        seen = []

        def spy(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            seen.append(
                {
                    "sql": sql,
                    "params": list(params),
                    "many": many,
                    "alias": context["connection"].alias,
                    "cursor": type(context["cursor"]).__name__,
                }
            )
            return execute(sql, params, many, context)

        with connections[ALIAS].execute_wrapper(spy):
            names = [name async for name in _ada()]
        return {"names": names, "seen": seen}

    @api.get("/skipped")
    async def skipped():
        try:
            with connections[ALIAS].execute_wrapper(_skip_the_query):
                return [name async for name in _ada()]
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__}

    @api.get("/blocked")
    async def blocked():
        def blocker(*args: Any) -> Any:
            raise RuntimeError("No queries in this block.")

        try:
            with connections[ALIAS].execute_wrapper(blocker):
                return [name async for name in _ada()]
        except RuntimeError as error:
            return {"error": type(error).__qualname__, "message": str(error)}

    @api.get("/twice")
    async def twice():
        posts = _posts().order_by("id")
        first = [post async for post in posts]
        second = [post async for post in posts]
        return {"rows": len(first), "same_objects": all(a is b for a, b in zip(first, second, strict=True))}

    @api.get("/cancelled-query")
    async def cancelled_query():
        # Open the one connection of the loop.
        before = await _backend_pid()
        try:
            await asyncio.wait_for(_backend_pid(nap=30), timeout=0.05)
        except TimeoutError:
            # With one connection for the loop, this read needs the connection of the cancelled query.
            following = await asyncio.wait_for(_backend_pid(), timeout=5)
            return {"same_connection": following == before}
        return {"same_connection": None}

    @api.get("/late-cancel-request")
    async def late_cancel_request():
        # Open the one connection of the loop.
        await _backend_pid()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_backend_pid(nap=0.2), timeout=0.1)
        # The cancelled query ends at 0.2 seconds. Its cancel request reaches the server later.
        try:
            await asyncio.wait_for(_backend_pid(nap=1), timeout=10)
        except Exception as error:
            return {"next": type(error).__qualname__}
        return {"next": "ok"}

    @api.get("/cancelled-waiter")
    async def cancelled_waiter():
        # Open the one connection of the loop, so the first query below takes it at once.
        await _backend_pid()

        async def first_query() -> int:
            pid = await _backend_pid()
            # The connection is free again and the second query has its turn, but did not run yet.
            second.cancel()
            return pid

        first = asyncio.ensure_future(first_query())
        second = asyncio.ensure_future(_backend_pid())
        third = asyncio.ensure_future(_backend_pid())
        pids = await asyncio.wait_for(asyncio.gather(first, third), timeout=5)
        return {"same_connection": pids[0] == pids[1], "second_cancelled": second.cancelled()}

    @api.get("/connect-error")
    async def connect_error():
        try:
            return [name async for name in Author.objects.using(ALIAS).values_list("name", flat=True)]
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__}

    @api.get("/tags")
    async def tags():
        posts = _posts().prefetch_related("tags").order_by("id")
        # ``post.tags.all()`` reads the prefetched rows. Without them it would query on the event loop.
        return [[post.title, sorted(tag.name for tag in post.tags.all())] async for post in posts]

    @api.get("/division-by-zero")
    async def division_by_zero():
        try:
            return [author.id async for author in Author.objects.using(ALIAS).extra(where=["1 / (id - id) = 1"])]
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__}

    @api.get("/large-result/{size}")
    async def large_result(size: str):
        return _digest([value async for value in _large_values(size)])

    @api.get("/large-statement")
    async def large_statement():
        text = "x" * LARGE_STATEMENT
        probe = await _probes().annotate(length=RawSQL("length(%s)", [text])).aget(label="a")
        return {"length": probe.length}

    @api.get("/error/{name}")
    async def error(name: str):
        try:
            return [probe.label async for probe in ERROR_QUERIES[name]()]
        except Exception as error:
            return _error_outcome(error)

    @api.get("/notice")
    async def notice():
        probe = await asyncio.wait_for(_probes().annotate(value=RawSQL("bolt_notice()", [])).aget(label="a"), 10)
        return {"value": probe.value}

    @api.get("/statement/{name}")
    async def statement(name: str):
        try:
            return {"rows": await async_orm.fetch(ALIAS, STATEMENTS[name], None)}
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__, "message": str(error)}

    @api.get("/two-at-once")
    async def two_at_once():
        return list(await asyncio.gather(_backend_pid(), _backend_pid()))

    @api.get("/many-at-once/{count}")
    async def many_at_once(count: int):
        return {"connections": len(set(await asyncio.gather(*(_backend_pid() for _ in range(count)))))}

    @api.get("/wait-too-long")
    async def wait_too_long():
        slow = LoopProbe.objects.using(ALIAS).annotate(nap=RawSQL("(SELECT 1 FROM pg_sleep(1))", []))
        held, waited = await asyncio.gather(slow.aget(label="a"), _backend_pid(), return_exceptions=True)
        return {
            "held": held.label,
            "module": type(waited).__module__,
            "error": type(waited).__qualname__,
            "message": str(waited),
        }

    @api.get("/behind-a-slow-read")
    async def behind_a_slow_read():
        async def value(index: int) -> Any:
            probes = LoopProbe.objects.using(ALIAS).annotate(pid=RawSQL("pg_backend_pid()", []))
            try:
                probe = await probes.annotate(value=RawSQL("%s", [index])).aget(label="a")
            except Exception as error:
                return type(error).__qualname__, None
            return probe.value, probe.pid

        # The slow read is first, so each other read starts while its statement is in flight.
        slow, *others = await asyncio.gather(_backend_pid(nap=0.5), *(value(index) for index in range(12)))
        return {
            "values": [outcome for outcome, _pid in others],
            "on_the_connection_of_the_slow_read": [pid == slow for _outcome, pid in others],
        }

    @api.get("/an-error-between-reads")
    async def an_error_between_reads():
        async def divide(by: int) -> Any:
            try:
                probe = await LoopProbe.objects.using(ALIAS).annotate(value=RawSQL("6 / %s", [by])).aget(label="a")
            except Exception as error:
                return {"module": type(error).__module__, "error": type(error).__qualname__}
            return probe.value

        _slow, *outcomes = await asyncio.gather(_backend_pid(nap=0.5), divide(1), divide(0), divide(2))
        return outcomes

    @api.get("/beside-a-slow-read")
    async def beside_a_slow_read():
        # Each of these reads is alone on its connection, so the pool learns the time of a fast read.
        for _ in range(5):
            await _backend_pid(nap=0)
        slow = asyncio.ensure_future(_backend_pid(nap=1.5))
        # The statement of the slow read is now in flight for much longer than a fast read.
        await asyncio.sleep(0.2)

        async def fast_read() -> tuple[int, bool]:
            pid = await _backend_pid(nap=0)
            return pid, not slow.done()

        fast = await asyncio.gather(*(fast_read() for _ in range(20)))
        slow_pid = await slow
        fast_pids = {pid for pid, _ in fast}
        return {
            "connections_of_the_fast_reads": len(fast_pids),
            "a_fast_read_behind_the_slow_read": slow_pid in fast_pids,
            "fast_reads_finished_first": all(finished_first for _, finished_first in fast),
        }

    @api.get("/stop-a-read-behind-another")
    async def stop_a_read_behind_another():
        # Open the one connection of the loop.
        await _backend_pid()
        first = asyncio.ensure_future(_backend_pid(nap=0.5))
        second = asyncio.ensure_future(_backend_pid())
        await asyncio.sleep(0.1)
        # The server runs the statement of the first read, and the statement of the second read is behind it.
        second.cancel()
        try:
            pid = await first
        except Exception as error:
            return {"first": type(error).__qualname__}
        return {"first": "ok", "second_cancelled": second.cancelled(), "same_connection": await _backend_pid() == pid}

    @api.get("/unsent-statement")
    async def unsent_statement():
        outcomes = []
        # psycopg has no SQL text for this parameter, so the statement of the first read does not go out.
        for parameter in (object(), 7):
            try:
                probe = await _probes().annotate(value=RawSQL("%s", [parameter])).aget(label="a")
            except Exception as error:
                outcomes.append({"module": type(error).__module__, "error": type(error).__qualname__})
            else:
                outcomes.append(probe.value)
        return outcomes

    @api.get("/two-slow-reads-outcome")
    async def two_slow_reads_outcome():
        outcomes = await asyncio.gather(_backend_pid(nap=20), _backend_pid(nap=20), return_exceptions=True)
        return [{"module": type(outcome).__module__, "error": type(outcome).__qualname__} for outcome in outcomes]

    @api.get("/session")
    async def session():
        probe = await (
            LoopProbe.objects.using(ALIAS)
            .annotate(
                statement_timeout=RawSQL("current_setting('statement_timeout')", []),
                tenant=RawSQL("current_setting('app.tenant', true)", []),
            )
            .aget(label="a")
        )
        published = [flag async for flag in _posts().values_list("published", flat=True).order_by("id")]
        return {
            "statement_timeout": probe.statement_timeout,
            "tenant": probe.tenant,
            "published": published,
            "built_on": probe.built_on,
        }

    @api.get("/chunks/{name}")
    async def chunks(name: str):
        queryset, plain = QUERIES[name]
        # Two rows for each chunk, so a query with three rows needs two chunks.
        return [plain(row) async for row in queryset().aiterator(chunk_size=2)]

    @api.get("/chunk-threads")
    async def chunk_threads():
        probes = LoopProbe.objects.using(ALIAS).order_by("id")
        return {
            "handler": threading.current_thread().name,
            "aiterator": [probe.built_on async for probe in probes.aiterator(chunk_size=1)],
        }

    @api.get("/chunk-backends/{rows}")
    async def chunk_backends(rows: int):
        """Read ``rows`` rows of a cursor, with another read after each row. Give the connection of each row."""
        pids = []
        other = []
        async for probe in _probe_with_backend_pid().aiterator(chunk_size=1):
            pids.append(probe.pid)
            other.append(await _backend_pid())
            if len(pids) == rows:
                break
        return {"pids": pids, "other": other}

    @api.get("/cancelled-cursor")
    async def cancelled_cursor():
        # Open the one connection of the loop.
        before = await _backend_pid()
        slow = _probe_with_backend_pid().annotate(nap=RawSQL("(SELECT 1 FROM pg_sleep(0.3))", []))
        try:
            await asyncio.wait_for(anext(slow.aiterator(chunk_size=1)), timeout=0.05)
        except TimeoutError:
            # This read needs the place that the cursor of the cancelled read has on the connection.
            following = await asyncio.wait_for(_backend_pid(), timeout=10)
            return {"same_connection": following == before}
        return {"same_connection": None}

    @api.get("/chunks-together")
    async def chunks_together():
        async def labels() -> list[Any]:
            return [[probe.label, probe.pid] async for probe in _probe_with_backend_pid().aiterator(chunk_size=1)]

        return await asyncio.gather(labels(), labels(), labels())

    @api.get("/chunks-with-prefetch")
    async def chunks_with_prefetch():
        posts = _posts().prefetch_related("tags").order_by("id")
        return [
            [post.title, sorted(tag.name for tag in post.tags.all())] async for post in posts.aiterator(chunk_size=2)
        ]

    @api.get("/chunks-of-size/{size}")
    async def chunks_of_size(size: int):
        try:
            return [name async for name in Author.objects.using(ALIAS).values_list("name", flat=True).aiterator(size)]
        except ValueError as error:
            return {"error": str(error)}

    @api.get("/chunks-division-by-zero")
    async def chunks_division_by_zero():
        authors = Author.objects.using(ALIAS).extra(where=["1 / (id - id) = 1"])
        try:
            return [author.id async for author in authors.aiterator(chunk_size=2)]
        except Exception as error:
            return {"module": type(error).__module__, "error": type(error).__qualname__}

    @api.get("/authors")
    async def authors():
        return [name async for name in Author.objects.using(ALIAS).values_list("name", flat=True).order_by("id")]

    return api


def _as_json(value: Any) -> Any:
    return json.loads(json.dumps(value))


def test_async_for_and_aget_build_their_rows_on_the_thread_of_the_handler(on_loop):
    """The query runs from the event loop, so Django builds the rows on the thread of the handler."""
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()

    handler = threads["handler"]
    assert not handler.startswith(ORM_THREAD)
    assert threads == {"handler": handler, "async_for": [handler, handler], "aget": handler}


def test_the_reads_use_the_orm_pool_when_the_setting_is_off(loop_db):
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()

    assert _built_on_orm_threads(threads), threads
    assert not threads["handler"].startswith(ORM_THREAD)


def _thread_names(rows: Any) -> list[str]:
    """The thread names in the rows of a response, and the rows with no thread name."""
    names = []
    if isinstance(rows, list):
        for row in rows:
            for key in ("built_on", "builtOn"):
                if key in row:
                    names.append(row.pop(key))
    return names


@pytest.mark.parametrize("name", RETURNED)
def test_a_returned_queryset_gives_the_response_of_the_thread_path(loop_db, name):
    # The route with the unknown field gives a 500. The client must not raise the error of the server.
    with TestClient(_api(), raise_server_exceptions=False) as client:
        threads = client.get(f"/returned/{name}")
    with (
        override_settings(BOLT_ASYNC_ORM_ON_LOOP=True),
        TestClient(_api(), raise_server_exceptions=False) as client,
    ):
        loop = client.get(f"/returned/{name}")
    concurrency.check_pool_environment()

    assert loop.status_code == threads.status_code == (500 if name == "unknown-field" else 200)
    thread_rows, loop_rows = threads.json(), loop.json()
    built_by_threads, built_by_loop = _thread_names(thread_rows), _thread_names(loop_rows)
    assert loop_rows == thread_rows
    assert all(name.startswith(ORM_THREAD) for name in built_by_threads), built_by_threads
    assert not any(name.startswith(ORM_THREAD) for name in built_by_loop), built_by_loop
    if name in ("struct", "renamed", "serializer", "computed", "values"):
        assert len(built_by_loop) == 2


def _built_on_the_handler_thread(threads: dict[str, Any]) -> bool:
    return all(name == threads["handler"] for name in (*threads["async_for"], threads["aget"]))


def _built_on_orm_threads(threads: dict[str, Any]) -> bool:
    return all(name.startswith(ORM_THREAD) for name in (*threads["async_for"], threads["aget"]))


def test_a_route_with_django_middleware_reads_on_its_lane(on_loop):
    """The lane of the request keeps state for the request, such as the schema of a tenant."""
    with TestClient(_lane_api()) as client:
        threads = client.get("/threads").json()

    lane = threads["aget"]
    assert lane != threads["handler"], threads
    assert not lane.startswith(ORM_THREAD), threads
    assert threads["async_for"] == [lane, lane]


@pytest.fixture
def postgis_db(on_loop, monkeypatch):
    """Use the PostGIS wrapper for all new connections to this database."""
    if not POSTGIS:
        pytest.skip("Set DJANGO_BOLT_TEST_POSTGIS=1 to run the PostGIS tests.")
    with connections[ALIAS].cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    connections[ALIAS].close()
    del connections[ALIAS]
    database = {**connections.settings[ALIAS], "ENGINE": "django.contrib.gis.db.backends.postgis"}
    monkeypatch.setitem(connections.settings, ALIAS, database)
    return on_loop


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("mixed", [False, True])
def test_postgis_compiles_nonspatial_selects(postgis_db, loop_selects, monkeypatch, mixed):
    if mixed:
        plain = {**connections.settings[ALIAS], "ENGINE": "django.db.backends.postgresql"}
        monkeypatch.setitem(connections.settings, "plain_postgres", plain)
    api = BoltAPI()

    @api.get("/titles")
    async def titles():
        db = connections[ALIAS]
        query = _posts().filter(pk__gte=2).order_by("pk").values_list("title", flat=True)
        # PostGIS alone does not need to replace Django's query builder.
        assert (_orm_native.compile_select(query, db, "all") is not None) is mixed
        compiler = query.query.get_compiler(using=ALIAS)
        assert _orm_resolved.compile_statement(compiler) is not None
        assert not _orm_writes._safe_backend(db)
        update = _posts().filter(pk=2).query.chain(UpdateQuery)
        update.add_update_values({"title": "New title"})
        assert _orm_resolved.compile_statement(update.get_compiler(using=ALIAS)) is None
        with monkeypatch.context() as patch:
            patch.setattr(type(db.ops), "quote_name", lambda *_: "invalid")
            assert _orm_resolved.compile_statement(query.query.get_compiler(using=ALIAS)) is None
        with monkeypatch.context() as patch:
            patch.setattr(type(db), "pattern_ops", {})
            assert _orm_resolved.compile_statement(query.query.get_compiler(using=ALIAS)) is None
        return {"titles": [title async for title in query]}

    with TestClient(api) as client:
        assert client.get("/titles").json() == {"titles": ["Lanes", "Pools"]}
    assert len(loop_selects) == 1


@pytest.mark.parametrize("on_loop", [{}], indirect=True)
@override_settings(BOLT_ASYNC_ORM_NATIVE=False)
def test_postgis_can_disable_native_reads(postgis_db, loop_selects):
    api = BoltAPI()

    @api.get("/titles")
    async def titles():
        query = _posts().order_by("pk").values_list("title", flat=True)
        assert _orm_resolved.compile_statement(query.query.get_compiler(using=ALIAS)) is None
        return {"titles": [title async for title in query]}

    with TestClient(api) as client:
        assert client.get("/titles").json() == {"titles": ["Loops", "Lanes", "Pools"]}
    assert len(loop_selects) == 1


def test_postgis_binding_only_accepts_djangos_serialized_adapter(postgis_db):
    class CustomAdapter(PostGISAdapter):
        pass

    point = Point(2, 48, srid=4326)
    database = connections[ALIAS].Database
    value = PostGISAdapter(point)
    assert can_bind((value,), database)
    assert not can_bind((CustomAdapter(point),), database)
    value.ewkb = object()
    assert not can_bind((value,), database)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@isolate_apps()
def test_postgis_converts_spatial_rows_on_the_loop_after_a_reconnect(postgis_db, monkeypatch):
    # A second PostgreSQL alias can enable the native compiler for this process.
    if connections[ALIAS].features.uses_server_side_binding:
        plain = {**connections.settings[ALIAS], "ENGINE": "django.db.backends.postgresql"}
        monkeypatch.setitem(connections.settings, "plain_postgres", plain)

    class Place(models.Model):
        point = PointField(srid=4326, null=True)
        location = PointField(srid=4326, geography=True, null=True)
        built_on = ThreadNameField(max_length=50, default="")

        class Meta:
            app_label = "django_bolt"

    with connections[ALIAS].schema_editor() as editor:
        editor.create_model(Place)
    origin = Point(2, 48, srid=4326)
    places = Place.objects.using(ALIAS)
    places.create(point=origin, location=origin)
    other = Point(3, 49, srid=4326)
    places.create(point=other, location=other)
    places.create()

    def api() -> BoltAPI:
        app = BoltAPI()

        @app.get("/places")
        async def nearby():
            query = places.filter(location__dwithin=(origin, D(m=100))).annotate(distance=Distance("location", origin))
            assert _orm_native.compile_select(query, connections[ALIAS], "all") is None
            assert _orm_resolved.compile_statement(query.query.get_compiler(using=ALIAS)) is None
            place = await query.aget()
            empty = await places.aget(location__isnull=True)
            return {
                "on_loop": place.built_on == empty.built_on == threading.current_thread().name,
                "geometry": place.point.coords,
                "geography": place.location.coords,
                "srid": place.location.srid,
                "distance": place.distance.m,
                "nulls": [empty.point, empty.location],
            }

        return app

    expected = _with_the_setting_off(api, "/places")
    assert expected == {
        "on_loop": False,
        "geometry": [2, 48],
        "geography": [2, 48],
        "srid": 4326,
        "distance": 0,
        "nulls": [None, None],
    }
    expected["on_loop"] = True
    with TestClient(api()) as client:
        assert client.get("/places").json() == expected
        connections[ALIAS].close()
        assert terminate_backends(postgis_db.params, postgis_db.application_name) >= 1
        assert client.get("/places").json() == expected


def test_postgis_keeps_the_transaction_and_reuses_the_connection_after_cancellation(postgis_db, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        assert client.get("/thread-transaction").json() == ["Uncommitted"]
        assert client.get("/cancelled-query").json() == {"same_connection": True}


@pytest.mark.parametrize("method", ["aget", "aiterator", "aaggregate"])
def test_postgis_distance_with_a_cold_srid_cache(postgis_db, method):
    # Each test has a new database alias. Django has no SRID metadata for it yet.
    app = BoltAPI()

    @app.get("/distance")
    async def distance():
        origin = Point(2, 48, srid=4326)
        location = models.Value(origin, output_field=PointField(geography=True, srid=4326))
        expression = Distance(location, origin)
        probes = _probes().filter(label="a")
        if method == "aaggregate":
            result = await probes.aaggregate(farthest=Max(expression))
            return result["farthest"].m
        annotated = probes.annotate(distance=expression)
        if method == "aget":
            row = await annotated.aget()
        else:
            (row,) = [item async for item in annotated.aiterator(chunk_size=1)]
        return row.distance.m

    @app.get("/next-read")
    async def next_read():
        row = await _probes().aget(label="b")
        return {"on_loop": row.built_on == threading.current_thread().name}

    with TestClient(app) as client:
        assert client.get("/distance").json() == 0
        assert client.get("/next-read").json() == {"on_loop": True}


def test_aget_uses_the_database_that_filter_selects(postgis_db, monkeypatch):
    """The filtered clone can select a different connection from the original QuerySet."""
    archive = f"{ALIAS}_archive"
    options = {**connections.settings[ALIAS]["OPTIONS"], "application_name": archive}
    monkeypatch.setitem(connections.settings, archive, {**connections.settings[ALIAS], "OPTIONS": options})

    class Routed(QuerySet):
        def filter(self, *args: Any, **kwargs: Any) -> QuerySet:
            return super().filter(*args, **kwargs).using(archive)

    def api() -> BoltAPI:
        app = BoltAPI()

        @app.get("/routed")
        async def routed():
            authors = Routed(model=Author, using=ALIAS).annotate(
                source=RawSQL("current_setting('application_name')", [])
            )
            author = await authors.aget(name="Ada")
            return {"connection": author.source, "alias": author._state.db}

        return app

    expected = _with_the_setting_off(api, "/routed")
    assert expected == {"connection": archive, "alias": archive}
    with TestClient(api()) as client:
        assert client.get("/routed").json() == expected


def test_aaggregate_uses_a_thread_when_a_converter_queries(postgis_db):
    class AuthorName(models.IntegerField):
        def from_db_value(self, value, expression, connection):
            return Author.objects.using(connection.alias).get(pk=value).name

    def api() -> BoltAPI:
        app = BoltAPI()

        @app.get("/aggregate-name")
        async def aggregate_name():
            return await Author.objects.using(ALIAS).aaggregate(last=Max("pk", output_field=AuthorName()))

        return app

    expected = _with_the_setting_off(api, "/aggregate-name")
    assert expected == {"last": "Cy"}
    with TestClient(api()) as client:
        assert client.get("/aggregate-name").json() == expected


class ReadNumber(IntegerField):
    def from_db_value(self, value, expression, connection):
        with connection.cursor() as cursor:
            assert connection is connections[ALIAS]
            cursor.execute("SELECT %s", [value])
            return cursor.fetchone()[0]


@pytest.mark.parametrize("disable_cursors", [False, True])
@pytest.mark.parametrize("loop_reads", [False, True])
def test_postgis_aiterator_converter_uses_the_connection_of_each_thread(
    postgis_db, monkeypatch, disable_cursors, loop_reads
):
    monkeypatch.setitem(connections.settings[ALIAS], "DISABLE_SERVER_SIDE_CURSORS", disable_cursors)
    with connections[ALIAS].cursor() as cursor:
        cursor.execute("CREATE SEQUENCE read_number")

    app = BoltAPI()

    @app.get("/numbers")
    async def numbers():
        counter = RawSQL("nextval('read_number')", (), output_field=ReadNumber())
        probes = _probes().order_by("label").annotate(number=counter)
        return [[row.label, row.number] async for row in probes.aiterator(chunk_size=1)]

    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=loop_reads), TestClient(app) as client:
        response = client.get("/numbers")
    assert response.status_code == 200, response.text
    assert response.json() == [["a", 1], ["b", 2]]


def test_postgis_aggregate_converts_the_original_row_once_on_a_thread(postgis_db):
    with connections[ALIAS].cursor() as cursor:
        cursor.execute("CREATE SEQUENCE read_number")

    app = BoltAPI()

    @app.get("/number")
    async def number():
        counter = RawSQL("nextval('read_number')", ())
        return await _probes().filter(label="a").aaggregate(number=Max(counter, output_field=ReadNumber()))

    with TestClient(app) as client:
        assert client.get("/number").json() == {"number": 1}
        assert client.get("/number").json() == {"number": 2}


@pytest.mark.parametrize("method", ["aget", "aiterator"])
def test_postgis_annotated_models_remember_a_querying_receiver(postgis_db, method):
    built = []

    def receiver(sender, instance, **kwargs):
        built.append(threading.current_thread().name)
        instance.authors = Author.objects.using(ALIAS).count()

    app = BoltAPI()

    @app.get("/annotated")
    async def annotated():
        probes = _probes().filter(label="a").annotate(marker=models.Value(1))
        if method == "aget":
            row = await probes.aget()
        else:
            (row,) = [item async for item in probes.aiterator(chunk_size=1)]
        return row.marker

    post_init.connect(receiver, sender=LoopProbe)
    try:
        with TestClient(app) as client:
            assert client.get("/annotated").json() == 1
            built.clear()
            assert client.get("/annotated").json() == 1
    finally:
        post_init.disconnect(receiver, sender=LoopProbe)
    assert len(built) == 1
    assert built[0].startswith(ORM_THREAD)


def test_a_database_with_a_custom_backend_reads_on_the_orm_pool(on_loop, monkeypatch):
    """A custom backend can change how a connection opens. A loop connection would not have that change."""
    custom = {**connections.settings[ALIAS], "ENGINE": "tests.integration.custom_postgresql_backend"}
    monkeypatch.setitem(connections.settings, ALIAS, custom)
    # The next read of the alias makes a wrapper of the custom class.
    connections[ALIAS].close()
    del connections[ALIAS]
    try:
        with TestClient(_api()) as client:
            threads = client.get("/threads").json()
    finally:
        connections[ALIAS].close()

    assert _built_on_orm_threads(threads), threads


def _ada() -> Any:
    return Author.objects.using(ALIAS).filter(name="Ada").values_list("name", flat=True)


def test_debug_logs_a_read_of_the_loop_as_django_logs_a_query(on_loop, caplog):
    """With ``DEBUG``, ``connection.queries`` and the ``django.db.backends`` logger get each query."""
    with CaptureQueriesContext(connections[ALIAS]) as captured:
        assert list(_ada()) == ["Ada"]
    expected_sql = captured[-1]["sql"]

    caplog.set_level(logging.DEBUG, logger="django.db.backends")
    with override_settings(DEBUG=True), TestClient(_api()) as client:
        # The first read of a loop reads the state of a Django connection, with a query of its own.
        assert client.get("/authors").status_code == 200
        caplog.clear()
        logged = client.get("/query-log").json()

    handler = logged["handler"]
    assert not handler.startswith(ORM_THREAD)
    assert logged == {"handler": handler, "names": ["Ada"], "sql": expected_sql, "has_time": True}
    records = [record for record in caplog.records if record.name == "django.db.backends"]
    assert [(record.sql, record.params, record.alias) for record in records] == [(expected_sql, ("Ada",), ALIAS)]
    assert records[0].duration > 0


@pytest.mark.parametrize("path", ["/wrapped", "/skipped", "/blocked"])
def test_a_wrapper_that_a_handler_installs_has_the_effect_of_the_thread_path(on_loop, path):
    """The wrapper is on the connection of the event loop thread. A thread that reads has its own connection."""
    expected = _with_the_setting_off(_api, path)

    with TestClient(_api()) as client:
        response = client.get(path)
        after = client.get("/authors")

    assert response.status_code == 200, response.text
    assert response.json() == expected
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_wrapper_that_a_connection_created_receiver_installs_gets_the_query_and_its_error(on_loop, caplog):
    """A tool installs its wrapper on each new connection of Django. A wrapper is sync code around the query."""
    seen = []

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        try:
            return execute(sql, params, many, context)
        except Exception as error:
            seen.append(type(error).__qualname__)
            raise
        finally:
            seen.append(sql)

    def install(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            connection.execute_wrappers.append(record)

    caplog.set_level(logging.INFO, logger="django_bolt.async_orm")
    connection_created.connect(install)
    try:
        with TestClient(_api()) as client:
            threads = client.get("/threads").json()
            seen.clear()
            error = client.get("/division-by-zero").json()
            connections[ALIAS].close()
            # The requests can use different workers. A worker that ran only
            # /threads may still hold a healthy connection. Close the workers'
            # Django connections before checking the independent loop connection.
            _close_orm_threads()
            on_loop.wait_for_backends(0)
    finally:
        connection_created.disconnect(install)

    assert _built_on_orm_threads(threads), threads
    assert error == {"module": "django.db.utils", "error": "DataError"}
    assert len(seen) == 2, seen
    assert seen[0] == "DataError"
    assert seen[1].startswith('SELECT "django_bolt_author"."id"')
    assert _loop_log(caplog) == [
        f"The async ORM reads of the database {ALIAS!r} run on the event loop.",
        f"The async ORM reads of the database {ALIAS!r} use the ORM thread pool: "
        "a connection_created receiver installs an execute wrapper.",
    ]


def test_a_read_on_another_event_loop_uses_the_orm_pool(on_loop):
    """A pool of loop connections lives as long as its loop. Only the loop of a worker lives that long."""
    with TestClient(_api()):
        built_on = asyncio.run(_probe_threads_on_this_loop())

    assert len(built_on) == 2
    assert all(name.startswith(ORM_THREAD) for name in built_on), built_on


def test_an_expression_that_reads_the_server_version_compiles_on_the_event_loop(on_loop):
    """Each request has a connection wrapper of its own on the event loop thread, so each read gives it the version."""
    with TestClient(_api()) as client:
        results = [client.get("/compiled/server_version").json() for _ in range(2)]

    version = connections[ALIAS].pg_version
    for result in results:
        assert result == {"handler": result["handler"], "built_on": result["handler"], "value": version}


def test_an_expression_that_needs_a_connection_to_compile_uses_the_orm_pool(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/compiled/opens_connection")

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["value"] == 7
    assert result["built_on"].startswith(ORM_THREAD), result


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_async_for_gives_the_rows_of_the_sync_orm(on_loop, name):
    queryset, plain = QUERIES[name]
    expected = _as_json([plain(row) for row in queryset()])

    with TestClient(_api()) as client:
        response = client.get(f"/rows/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected
    if name not in ("empty_in", "none"):
        assert expected, "the query of this case must select rows"


@pytest.mark.parametrize("name", sorted(QUERIES))
def test_aiterator_gives_the_rows_of_the_sync_orm(on_loop, name):
    queryset, plain = QUERIES[name]
    expected = _as_json([plain(row) for row in queryset().iterator(chunk_size=2)])

    with TestClient(_api()) as client:
        response = client.get(f"/chunks/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_aiterator_builds_its_rows_on_the_thread_of_the_handler(on_loop):
    with TestClient(_api()) as client:
        threads = client.get("/chunk-threads").json()

    handler = threads["handler"]
    assert not handler.startswith(ORM_THREAD)
    assert threads == {"handler": handler, "aiterator": [handler, handler]}


def test_aiterator_uses_the_orm_pool_when_the_setting_is_off(loop_db):
    with TestClient(_api()) as client:
        threads = client.get("/chunk-threads").json()

    assert all(name.startswith(ORM_THREAD) for name in threads["aiterator"]), threads


def _wait_for_last_statement(db: LoopDb, pid: int, start: str) -> str:
    """Wait until the last statement of the connection ``pid`` starts with ``start``."""
    deadline = time.monotonic() + 5
    while not (statement := _last_statement(db, pid)).startswith(start):
        assert time.monotonic() < deadline, statement
        time.sleep(0.01)
    return statement


@pytest.mark.parametrize("rows", [2, 1], ids=["to_the_last_row", "stopped_after_one_row"])
def test_aiterator_reads_a_cursor_of_the_server_on_one_connection_and_closes_it(on_loop, rows):
    """Django reads the chunks from a cursor of the server, and closes the cursor also when the read stops early."""
    with TestClient(_api()) as client:
        backends = client.get(f"/chunk-backends/{rows}").json()
        pids = backends["pids"]
        assert len(pids) == rows
        # Each chunk comes from the connection that has the cursor. The other reads use the other connection.
        assert len(set(pids)) == 1
        assert set(backends["other"]).isdisjoint(pids)
        _wait_for_last_statement(on_loop, pids[0], "CLOSE ")
        # The cursor gave its place on the connection back.
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]


def test_the_cursor_of_aiterator_gives_its_connection_back(on_loop, monkeypatch, one_statement_for_each_connection):
    """With one connection that takes one statement, the read after a cursor needs the place of the cursor."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 5.0)
    with TestClient(_api()) as client:
        threads = client.get("/chunk-threads").json()
        after = client.get("/authors")

    assert threads["aiterator"] == [threads["handler"]] * 2
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_read_that_stops_while_its_cursor_opens_gives_its_connection_back(
    on_loop, monkeypatch, one_statement_for_each_connection
):
    """The server can make the cursor after the read stopped. The cursor then closes, and its place comes back."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/cancelled-cursor")

    assert response.status_code == 200, response.text
    assert response.json() == {"same_connection": True}


def test_aiterator_of_a_model_whose_rows_need_a_query_builds_its_chunks_on_a_thread(on_loop):
    built = []

    def count_authors(sender: Any, instance: Any, **kwargs: Any) -> None:
        built.append(threading.current_thread().name)
        instance.authors = Author.objects.using(ALIAS).count()

    post_init.connect(count_authors, sender=LoopProbe)
    try:
        with TestClient(_api()) as client:
            response = client.get("/chunk-threads")
    finally:
        post_init.disconnect(count_authors, sender=LoopProbe)

    assert response.status_code == 200, response.text
    threads = response.json()
    assert all(name.startswith(ORM_THREAD) for name in threads["aiterator"]), threads
    # The event loop stopped at the first row. A thread then built that row again, and the row of the next chunk.
    assert len(threads["aiterator"]) == 2
    assert [name.startswith(ORM_THREAD) for name in built] == [False, True, True]


def test_aiterator_reads_many_cursors_at_one_time(on_loop):
    with TestClient(_api()) as client:
        streams = client.get("/chunks-together").json()

    assert len(streams) == 3
    for stream in streams:
        assert [label for label, _pid in stream] == ["b", "a"]
        assert len({pid for _label, pid in stream}) == 1


def test_aiterator_with_one_connection_reads_other_statements_between_its_chunks(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        backends = client.get("/chunk-backends/2").json()

    assert len(set(backends["pids"] + backends["other"])) == 1
    assert len(backends["pids"]) == 2


def test_aiterator_without_server_side_cursors_reads_the_rows_in_one_statement(on_loop, monkeypatch):
    """``DISABLE_SERVER_SIDE_CURSORS`` is for a connection pooler that gives each statement another connection."""
    monkeypatch.setitem(connections.settings[ALIAS], "DISABLE_SERVER_SIDE_CURSORS", True)
    with TestClient(_api()) as client:
        threads = client.get("/chunk-threads").json()
        backends = client.get("/chunk-backends/2").json()

    assert threads["aiterator"] == [threads["handler"]] * 2
    # No cursor keeps a place on the connection, so the other reads take the same idle connection.
    assert len(set(backends["pids"])) == 1
    assert backends["other"] == backends["pids"]


def test_aiterator_with_prefetch_related_loads_its_relations(on_loop):
    """Django populates the relation caches from the already fetched rows."""
    with TestClient(_api()) as client:
        response = client.get("/chunks-with-prefetch")

    assert response.status_code == 200, response.text
    assert response.json() == [["Loops", ["django", "rust"]], ["Lanes", ["rust"]], ["Pools", ["django", "rust"]]]


@pytest.mark.parametrize("size", [1, 3, 2000, 0])
def test_aiterator_takes_each_chunk_size_of_django(on_loop, size):
    with TestClient(_api()) as client:
        response = client.get(f"/chunks-of-size/{size}")

    expected = ["Ada", "Bob", "Cy"] if size else {"error": "Chunk size must be strictly positive."}
    assert sorted(response.json()) == sorted(expected)


def test_a_query_error_of_aiterator_is_the_django_error_and_the_next_query_works(on_loop):
    with TestClient(_api()) as client:
        error = client.get("/chunks-division-by-zero").json()
        after = client.get("/authors")

    assert error == {"module": "django.db.utils", "error": "DataError"}
    assert after.json() == ["Ada", "Bob", "Cy"]


@pytest.mark.parametrize("name", sorted(GETS))
def test_aget_gives_the_object_or_the_error_of_get(on_loop, name):
    queryset, arguments = GETS[name]
    try:
        expected = _get_outcome(None, queryset().get(**arguments))
    except Exception as error:
        expected = _get_outcome(error, None)

    with TestClient(_api()) as client:
        response = client.get(f"/get/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def _last_statement(db: LoopDb, pid: int) -> str:
    """The last statement that the server got on the connection ``pid``."""
    with psycopg.connect(**db.params, autocommit=True) as admin:
        (statement,) = admin.execute("SELECT query FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()
    return statement


def test_primary_key_reader_binds_each_key_and_reads_again(on_loop):
    read = primary_key_reader(Author, "name", "id", using=ALIAS)
    api = BoltAPI()

    @api.get("/rows")
    async def rows():
        return await asyncio.gather(read(1), read(2), read(99), read("3"))

    with TestClient(api) as client:
        assert client.get("/rows").json() == [["Ada", 1], ["Bob", 2], None, ["Cy", 3]]
        Author.objects.using(ALIAS).filter(pk=1).update(name="Updated")
        assert client.get("/rows").json() == [["Updated", 1], ["Bob", 2], None, ["Cy", 3]]


def test_primary_key_reader_uses_the_compiled_projection(on_loop):
    read = primary_key_reader(Author, "name", using=ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read_two():
        [(pid,)] = await async_orm.fetch(ALIAS, "SELECT pg_backend_pid()", ())
        return [pid, await read(1), await read(2)]

    with TestClient(api) as client:
        pid, first, second = client.get("/read").json()
        assert [first, second] == [["Ada"], ["Bob"]]
        statement = _last_statement(on_loop, pid)
        table = connections[ALIAS].ops.quote_name(Author._meta.db_table)
        assert f'SELECT {table}."name"' in statement
        assert f"FROM {table}" in statement
        assert statement.endswith("LIMIT 2")


def test_primary_key_reader_rejects_ambiguous_rows(on_loop):
    table = connections[ALIAS].ops.quote_name(Author._meta.db_table)
    with connections[ALIAS].cursor() as cursor:
        cursor.execute(f"CREATE TABLE other_authors () INHERITS ({table})")
        cursor.execute(f"INSERT INTO other_authors SELECT * FROM {table} WHERE id = 1")

    read = primary_key_reader(Author, "name", using=ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read_one():
        with pytest.raises(Author.MultipleObjectsReturned):
            await read(1)
        return [await read(2)]

    with TestClient(api) as client:
        assert client.get("/read").json() == [["Bob"]]


class _VisibleAuthors(models.Manager):
    def get_queryset(self):
        first = Author.objects.using(ALIAS).get(name="Ada")
        return super().get_queryset().exclude(pk=first.pk)


class VisibleAuthor(Author):
    objects = _VisibleAuthors()

    class Meta:
        app_label = "django_bolt"
        proxy = True


def test_primary_key_reader_keeps_a_manager_that_reads_the_database(on_loop):
    read = primary_key_reader(VisibleAuthor, "name", using=ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read_two():
        return [await read(1), await read(2)]

    with TestClient(api) as client:
        assert client.get("/read").json() == [None, ["Bob"]]


def test_primary_key_reader_keeps_django_converters_and_joins(on_loop):
    probe = primary_key_reader(LoopProbe, "built_on", using=ALIAS)
    post = primary_key_reader(BlogPost, "author__name", using=ALIAS)
    api = BoltAPI()

    @api.get("/rows")
    async def rows():
        return [await probe(1), await post(1), threading.current_thread().name]

    with TestClient(api) as client:
        converted, joined, name = client.get("/rows").json()
        assert converted == [name]
        assert joined == ["Ada"]


def test_aget_sends_the_sql_of_get(on_loop):
    """``get`` drops the order of the QuerySet and limits the rows. The database must get the same statement."""
    expected = _last_statement(on_loop, _probe_with_backend_pid().get(label="a").pid)

    with TestClient(_api()) as client:
        sent = _last_statement(on_loop, client.get("/get-backend-pid").json()["pid"])

    assert sent == expected
    assert "ORDER BY" not in sent
    assert "LIMIT 21" in sent


@pytest.mark.parametrize("name", sorted(ONE_ROW_QUERIES))
@pytest.mark.parametrize("method", ["first", "last", "exists"])
def test_afirst_alast_and_aexists_give_the_result_or_the_error_of_the_sync_call(on_loop, method, name):
    expected = {"outcome": _one_row_outcome(getattr(ONE_ROW_QUERIES[name](), method))}

    with TestClient(_api()) as client:
        response = client.get(f"/{method}/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


@pytest.mark.parametrize("name", sorted(ONE_ROW_QUERIES))
def test_acount_gives_the_result_or_the_error_of_the_sync_call(on_loop, name):
    expected = {"outcome": _one_row_outcome(ONE_ROW_QUERIES[name]().count)}

    with TestClient(_api()) as client:
        response = client.get(f"/count/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


@pytest.mark.parametrize("name", sorted(AGGREGATES))
def test_aaggregate_gives_the_result_or_the_error_of_the_sync_call(on_loop, name):
    try:
        expected = {"outcome": _aggregate_outcome(None, _aggregate_call(name, "aggregate")())}
    except Exception as error:
        expected = {"outcome": _aggregate_outcome(error, None)}

    with TestClient(_api()) as client:
        response = client.get(f"/aggregate/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


@pytest.mark.parametrize(
    ("path", "sync_call"),
    [
        ("/count/ordered", lambda: ONE_ROW_QUERIES["ordered"]().count()),
        # Django counts the rows of a slice in a subquery.
        ("/count/sliced", lambda: ONE_ROW_QUERIES["sliced"]().count()),
        ("/aggregate/several", lambda: _aggregate_call("several", "aggregate")()),
        ("/aggregate/over_an_annotation", lambda: _aggregate_call("over_an_annotation", "aggregate")()),
    ],
    ids=["count", "count_of_a_slice", "aggregate", "aggregate_over_a_subquery"],
)
def test_acount_and_aaggregate_send_the_sql_of_the_sync_call(on_loop, path, sync_call):
    sync_call()
    expected = _last_statement(on_loop, connections[ALIAS].connection.info.backend_pid)
    connections[ALIAS].close()

    with TestClient(_api()) as client:
        assert client.get(path).status_code == 200
        with psycopg.connect(**on_loop.params, autocommit=True) as admin:
            (sent,) = admin.execute(
                "SELECT query FROM pg_stat_activity WHERE application_name = %s ORDER BY query_start DESC LIMIT 1",
                (on_loop.application_name,),
            ).fetchone()

    assert sent == expected


def test_aexists_sends_the_sql_of_exists(on_loop):
    """``exists`` selects no column and limits the rows to one. The database must get the same statement."""
    assert ONE_ROW_QUERIES["ordered"]().exists()
    expected = _last_statement(on_loop, connections[ALIAS].connection.info.backend_pid)
    connections[ALIAS].close()

    with TestClient(_api()) as client:
        assert client.get("/exists/ordered").json() == {"outcome": True}
        with psycopg.connect(**on_loop.params, autocommit=True) as admin:
            (sent,) = admin.execute(
                "SELECT query FROM pg_stat_activity WHERE application_name = %s ORDER BY query_start DESC LIMIT 1",
                (on_loop.application_name,),
            ).fetchone()

    assert sent == expected
    assert "LIMIT 1" in sent


def test_afirst_and_alast_build_their_row_on_the_thread_of_the_handler(on_loop):
    with TestClient(_api()) as client:
        threads = client.get("/first-and-last-threads").json()

    handler = threads["handler"]
    assert not handler.startswith(ORM_THREAD)
    assert threads == {"handler": handler, "afirst": handler, "alast": handler}


@pytest.mark.parametrize(
    "path",
    [
        "/count/ordered",
        "/count/sliced",
        "/aggregate/several",
        "/aggregate/over_an_annotation",
        # The offset is after the last row, so the pagination sends only the statement of the count.
        "/authors-after/0?offset=50",
        # The pagination sends the statement of the count and the statement of the rows of the page.
        "/authors-after/0?limit=2&offset=1",
    ],
)
def test_a_count_and_an_aggregate_open_no_django_connection(on_loop, path):
    """A read on the thread path opens a connection of Django on an ORM thread. A read on the loop opens none."""
    opened = []

    def count(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            opened.append(threading.current_thread().name)

    with TestClient(_api()) as client:
        # The first read of a loop reads the state of a Django connection, and closes that connection.
        assert client.get("/authors").status_code == 200
        connection_created.connect(count)
        try:
            response = client.get(path)
        finally:
            connection_created.disconnect(count)

    assert response.status_code == 200, response.text
    assert opened == []


def test_the_pagination_of_bolt_counts_the_rows_as_with_the_setting_off(on_loop):
    expected = _with_the_setting_off(_api, "/authors-after/0?limit=2&offset=1")
    assert expected["total"] == 3
    assert [author["name"] for author in expected["items"]] == ["Bob", "Cy"]

    with TestClient(_api()) as client:
        response = client.get("/authors-after/0?limit=2&offset=1")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_a_serializer_validator_of_a_sync_handler_can_query(on_loop):
    """The validators of a sync handler run on a thread. Sync code cannot query on the event loop."""
    expected = _with_the_setting_off(_api, "/returned/validator-sync")
    assert [row["label"] for row in expected] == ["a", "b"]

    with TestClient(_api(), raise_server_exceptions=False) as client:
        response = client.get("/returned/validator-sync")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_a_read_uses_a_thread_when_the_database_router_queries(on_loop):
    """Django's own methods run the router on a thread. Sync code cannot query on the event loop."""
    with override_settings(DATABASE_ROUTERS=[_RouterThatQueries()]):
        expected = _with_the_setting_off(_api, "/routed-by-a-query")
        assert expected["labels"] == ["a", "b"]

        with TestClient(_api()) as client:
            response = client.get("/routed-by-a-query")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_acount_of_a_queryset_with_its_rows_uses_no_loop_connection(on_loop):
    """Django counts the rows that the QuerySet has. A connection that the count does not need can fail."""
    opened = []

    def count(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            opened.append(threading.current_thread().name)

    with TestClient(_api()) as client:
        connection_created.connect(count)
        try:
            response = client.get("/count-of-rows-from-a-thread")
        finally:
            connection_created.disconnect(count)

    assert response.status_code == 200, response.text
    assert response.json() == {"rows": 3, "count": 3}
    # The ORM pool opened one connection for the rows.
    assert len(opened) == 1, opened


def test_acount_uses_one_database_when_the_router_gives_another_for_each_call(on_loop):
    with override_settings(DATABASE_ROUTERS=[_AnotherDatabaseForEachCall()]), TestClient(_api()) as client:
        response = client.get("/routed-count")

    assert response.status_code == 200, response.text
    assert response.json() == {"count": 2}


def test_aexists_opens_no_django_connection(on_loop):
    """A read on the thread path opens a connection of Django on an ORM thread. A read on the loop opens none."""
    opened = []

    def count(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            opened.append(threading.current_thread().name)

    with TestClient(_api()) as client:
        # The first read of a loop reads the state of a Django connection, and closes that connection.
        assert client.get("/authors").status_code == 200
        connection_created.connect(count)
        try:
            response = client.get("/exists/ordered")
        finally:
            connection_created.disconnect(count)

    assert response.json() == {"outcome": True}
    assert opened == []


def test_a_queryset_that_has_its_rows_answers_from_them(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/cached")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "exists": True,
        "count": 1,
        "first_is_cached": True,
        "last_is_cached": False,
        "last_is_the_last_row": True,
    }


def test_a_second_async_for_reads_the_cache_of_the_queryset(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/twice")

    assert response.json() == {"rows": 3, "same_objects": True}


def test_a_queryset_with_prefetch_related_loads_its_relations(on_loop):
    """Django populates the relation caches from the already fetched rows."""
    with TestClient(_api()) as client:
        response = client.get("/tags")

    assert response.status_code == 200, response.text
    assert response.json() == [["Loops", ["django", "rust"]], ["Lanes", ["rust"]], ["Pools", ["django", "rust"]]]


def test_a_query_error_is_the_django_error_and_the_next_query_works(on_loop):
    with TestClient(_api()) as client:
        error = client.get("/division-by-zero").json()
        after = client.get("/authors")

    assert error == {"module": "django.db.utils", "error": "DataError"}
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_sql_read_api_shares_the_loop_connection_and_keeps_django_errors(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        pid = await _backend_pid(nap=0)
        rows = await fetch_all("WITH x AS (SELECT %s AS n) SELECT pg_backend_pid(), n FROM x", [42], using=ALIAS)
        with pytest.raises(DataError):
            await fetch_all("SELECT 1 / %s", [0], using=ALIAS)
        return [rows == [(pid, 42)], await fetch_all("SELECT 7", using=ALIAS)]

    with TestClient(api) as client:
        assert client.get("/read").json() == [True, [[7]]]


def test_sql_read_api_sees_uncommitted_rows_in_the_callers_transaction(on_loop):
    api = BoltAPI()

    @sync_to_async
    def inside():
        with transaction.atomic(using=ALIAS):
            with connections[ALIAS].cursor() as cursor:
                cursor.execute("CREATE TEMP TABLE bolt_visible (n integer) ON COMMIT DROP")
                cursor.execute("INSERT INTO bolt_visible VALUES (42)")
            return async_to_sync(fetch_all)("SELECT n FROM bolt_visible", using=ALIAS)

    @api.get("/read")
    async def read():
        return await inside()

    with TestClient(api) as client:
        assert client.get("/read").json() == [[42]]


def test_two_queries_of_one_request_run_on_two_connections(on_loop):
    with TestClient(_api()) as client:
        first, second = client.get("/two-at-once").json()

    assert first != second


def test_two_reads_that_start_together_open_two_connections(on_loop):
    """The first read of a loop opens one connection before it compiles. One of the two reads then uses it."""
    opened = []

    def count(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            opened.append(threading.current_thread().name)

    connections[ALIAS].close()
    connection_created.connect(count)
    try:
        with TestClient(_api()) as client:
            first, second = client.get("/two-at-once").json()
    finally:
        connection_created.disconnect(count)

    assert first != second
    assert len(opened) == 2, opened
    assert all(name.startswith(ORM_THREAD) for name in opened), opened


@pytest.fixture
def one_statement_for_each_connection(monkeypatch):
    """A connection takes one statement at a time, so a read at the connection limit waits for a connection."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "1")


def test_a_loop_opens_ten_connections_by_default(on_loop):
    """Each read at the same time gets a connection, up to the limit. The other reads use these connections."""
    with TestClient(_api()) as client:
        response = client.get("/many-at-once/12")

    assert response.status_code == 200, response.text
    assert response.json() == {"connections": 10}


def test_a_read_that_waits_for_the_acquire_time_fails_with_the_django_error(
    on_loop, monkeypatch, one_statement_for_each_connection
):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.2)
    with TestClient(_api()) as client:
        outcome = client.get("/wait-too-long").json()
        after = client.get("/authors")

    assert outcome == {
        "held": "a",
        "module": "django.db.utils",
        "error": "OperationalError",
        "message": (
            f"No loop connection to the database {ALIAS!r} came free in 0.2 seconds. "
            "Each of the 1 connections of DJANGO_BOLT_LOOP_CONNECTIONS was in use."
        ),
    }
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_read_at_the_connection_limit_goes_out_behind_the_statement_in_flight(on_loop, monkeypatch):
    """The reads do not wait for the connection: a read that waits fails after the acquire time, which is short here."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.2)
    with TestClient(_api()) as client:
        response = client.get("/behind-a-slow-read")

    assert response.status_code == 200, response.text
    assert response.json() == {"values": list(range(12)), "on_the_connection_of_the_slow_read": [True] * 12}


def test_a_statement_goes_to_the_database_before_the_result_of_the_statement_before(recorded_link, monkeypatch):
    """The relay sees the second statement while the server still runs the first one."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/two-marked-reads")

    assert response.status_code == 200, response.text
    assert response.json() == ["first-statement", "second-statement"]
    traffic = recorded_link.traffic

    def sent_at(marker: bytes) -> int:
        """The place in the traffic where the client sent all of ``marker``. A statement can come in parts."""
        sent = b""
        for at, (side, data) in enumerate(traffic):
            if side == "client":
                sent += data
                if marker in sent:
                    return at
        raise AssertionError(f"the client did not send {marker!r}")

    first_sent = sent_at(b"first-statement")
    second_sent = sent_at(b"second-statement")
    # The server sends nothing for the first statement until its sleep ends.
    first_result = next(at for at, (side, _data) in enumerate(traffic) if side == "server" and at > first_sent)
    assert second_sent < first_result, [(side, data[:40]) for side, data in traffic[first_sent:]]


def test_a_connection_takes_statements_up_to_the_pipeline_depth(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "3")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.2)
    with TestClient(_api()) as client:
        response = client.get("/behind-a-slow-read")

    assert response.status_code == 200, response.text
    # The slow read and two more reads have a place. The other reads wait for the acquire time.
    assert response.json()["values"] == [0, 1] + ["OperationalError"] * 10


def test_an_error_of_one_statement_does_not_fail_the_statements_behind_it(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.2)
    with TestClient(_api()) as client:
        response = client.get("/an-error-between-reads")

    assert response.status_code == 200, response.text
    assert response.json() == [6, {"module": "django.db.utils", "error": "DataError"}, 3]


def test_a_statement_that_does_not_go_out_gives_its_place_back(on_loop, monkeypatch, one_statement_for_each_connection):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.2)
    with TestClient(_api()) as client:
        response = client.get("/unsent-statement")

    assert response.status_code == 200, response.text
    assert response.json() == [{"module": "django.db.utils", "error": "ProgrammingError"}, 7]


def test_a_read_does_not_go_out_behind_a_slow_statement(on_loop, monkeypatch):
    """A statement behind a slow statement waits for it. The other connection takes the fast reads."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "2")
    with TestClient(_api()) as client:
        response = client.get("/beside-a-slow-read")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "connections_of_the_fast_reads": 1,
        "a_fast_read_behind_the_slow_read": False,
        "fast_reads_finished_first": True,
    }


def test_a_read_that_stops_behind_another_statement_does_not_stop_that_statement(on_loop, monkeypatch):
    """A cancel request names a connection. The server stops the statement that it runs then."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/stop-a-read-behind-another")

    assert response.status_code == 200, response.text
    assert response.json() == {"first": "ok", "second_cancelled": True, "same_connection": True}


def test_a_connection_older_than_the_lifetime_closes(on_loop, monkeypatch):
    monkeypatch.setattr(async_orm, "_lifetime_seconds", 0.3)
    with TestClient(_api()) as client:
        first = client.get("/get-backend-pid").json()["pid"]
        again = client.get("/get-backend-pid").json()["pid"]
        time.sleep(0.4)
        later = client.get("/get-backend-pid").json()["pid"]
        connections[ALIAS].close()
        on_loop.wait_for_backends(1)

    assert again == first
    assert later != first


@pytest.mark.parametrize("depth", [1, 2])
def test_loop_pool_stats_distinguish_the_queue_from_the_pipeline(on_loop, monkeypatch, depth):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", str(depth))
    api = BoltAPI()

    @api.get("/stats")
    async def stats():
        before = async_orm.pool_stats(ALIAS)
        await asyncio.gather(_backend_pid(nap=0.1), _backend_pid())
        first = async_orm.pool_stats(ALIAS)
        await _backend_pid(nap=0)
        return [before, first, async_orm.pool_stats(ALIAS), async_orm.pool_stats("unused")]

    with override_settings(BOLT_ORM_POOL_STATS=True), TestClient(api) as client:
        before, first, last, unused = client.get("/stats").json()
    assert before is unused is None
    assert first["connections"] == first["idle"] == 1
    assert first["in_flight"] == first["waiting"] == 0
    assert first["queued"] == (depth == 1)
    assert first["pipelined"] == (depth == 2)
    assert (first["wait_seconds"] > 0) == (depth == 1)
    assert last["immediate"] == first["immediate"] + 1


def test_loop_pool_stats_count_timeouts_and_cancelled_waiters(on_loop, monkeypatch, one_statement_for_each_connection):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_acquire_seconds", 0.1)
    api = BoltAPI()

    @api.get("/stats")
    async def stats():
        await _backend_pid(nap=0)
        busy = asyncio.create_task(_backend_pid(nap=0.5))
        cancelled = asyncio.create_task(_backend_pid())
        async with asyncio.timeout(3):
            while not async_orm.pool_stats(ALIAS)["waiting"]:
                await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            with pytest.raises(OperationalError):
                await _backend_pid()
            await busy
        return async_orm.pool_stats(ALIAS)

    with override_settings(BOLT_ORM_POOL_STATS=True), TestClient(api) as client:
        result = client.get("/stats").json()
    assert result["timeouts"] == result["cancelled"] == 1
    assert result["queued"] == 2
    assert result["waiting"] == 0


def test_loop_pool_stats_are_off_by_default(on_loop):
    api = BoltAPI()

    @api.get("/stats")
    async def stats():
        await _backend_pid(nap=0)
        return {"pool": async_orm.pool_stats(ALIAS)}

    with TestClient(api) as client:
        assert client.get("/stats").json() == {"pool": None}


def test_a_query_waits_when_each_connection_is_in_use(on_loop, monkeypatch, one_statement_for_each_connection):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        first, second = client.get("/two-at-once").json()

    assert first == second


def test_the_connection_of_a_cancelled_query_serves_the_next_query(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/cancelled-query")

    assert response.status_code == 200, response.text
    assert response.json() == {"same_connection": True}


def test_a_cancelled_waiter_gives_its_turn_to_the_next_waiter(on_loop, monkeypatch, one_statement_for_each_connection):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/cancelled-waiter")

    assert response.status_code == 200, response.text
    assert response.json() == {"same_connection": True, "second_cancelled": True}


def _allow_connections(db: LoopDb, allow: bool) -> None:
    with psycopg.connect(**{**db.params, "dbname": "postgres"}, autocommit=True) as admin:
        admin.execute(
            psycopg.sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS {}").format(
                psycopg.sql.Identifier(db.params["dbname"]), psycopg.sql.SQL("true" if allow else "false")
            )
        )


def test_a_failed_connection_is_the_django_error_and_a_later_read_works(on_loop):
    with TestClient(_api()) as client:
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
        connections[ALIAS].close()
        _allow_connections(on_loop, False)
        try:
            # The database of the test refuses the connection of this helper too.
            terminate_backends({**on_loop.params, "dbname": "postgres"}, on_loop.application_name)
            refused = client.get("/connect-error").json()
        finally:
            _allow_connections(on_loop, True)
        after = client.get("/authors")

    assert refused == {"module": "django.db.utils", "error": "OperationalError"}
    assert after.json() == ["Ada", "Bob", "Cy"]


class _YesNo(psycopg.adapt.Loader):
    def load(self, data: Any) -> str:
        return "yes" if bytes(data) == b"t" else "no"


def test_a_loop_connection_has_the_session_settings_and_the_adapters_of_a_django_connection(on_loop):
    """A ``connection_created`` receiver prepares each connection of Django. Django opens the loop connections too."""

    def prepare(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias != ALIAS:
            return
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = 4321")
            # A setting of the application, as a row-level-security policy reads it.
            cursor.execute("SET app.tenant = 'acme'")
        connection.connection.adapters.register_loader("bool", _YesNo)

    connection_created.connect(prepare)
    try:
        with TestClient(_api()) as client:
            session = client.get("/session").json()
            handler = client.get("/threads").json()["handler"]
    finally:
        connection_created.disconnect(prepare)
        # The connection of the test opened before the receiver. The next read opens a new one.
        connections[ALIAS].close()

    assert session == {
        "statement_timeout": "4321ms",
        "tenant": "acme",
        "published": ["yes", "no", "yes"],
        "built_on": handler,
    }


def test_a_handler_reads_the_uncommitted_rows_of_the_test(on_loop):
    """The test client gives the handlers the connection of an open transaction. Only that connection has its rows."""
    with transaction.atomic(using=ALIAS):
        Author.objects.using(ALIAS).create(name="Uncommitted", email="new@example.com")
        with TestClient(_api()) as client:
            response = client.get("/authors")
        transaction.set_rollback(True, using=ALIAS)

    assert response.json() == ["Ada", "Bob", "Cy", "Uncommitted"]


class _AuthModelsOnTheTestDatabase:
    """A database router: the user model is in the PostgreSQL database of the test."""

    def db_for_read(self, model: Any, **hints: Any) -> str | None:
        return ALIAS if model._meta.app_label in ("auth", "contenttypes") else None

    db_for_write = db_for_read


class _FilteredUserManager(models.Manager):
    """A manager with its own QuerySet. The user loader must ask it for each user."""

    def get_queryset(self) -> Any:
        return super().get_queryset().filter(is_staff=False)


@pytest.fixture
def users(loop_db):
    """The tables of the user model in the test database, with an active and an inactive user."""
    user_model = get_user_model()
    with connections[ALIAS].schema_editor() as editor:
        for model in (ContentType, Permission, Group, user_model):
            editor.create_model(model)
    with override_settings(DATABASE_ROUTERS=[_AuthModelsOnTheTestDatabase()]):
        yield {
            "active": user_model.objects.create(username="ada"),
            "inactive": user_model.objects.create(username="bob", is_active=False),
        }


def _auth_api() -> BoltAPI:
    api = BoltAPI()

    @api.get("/me", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
    async def me(request: Request):
        user = await request.auser()
        return {"username": getattr(user, "username", None), "is_user": isinstance(user, get_user_model())}

    @api.get("/warm-up")
    async def warm_up():
        return [name async for name in Author.objects.using(ALIAS).values_list("name", flat=True)]

    return api


def _me(client: TestClient, user: Any) -> Any:
    response = client.get("/me", headers={"Authorization": f"Bearer {create_jwt_for_user(user)}"})
    assert response.status_code == 200, response.text
    return response.json()


def test_auser_loads_the_user_with_no_django_connection(users):
    """The user load of the thread path opens a connection of Django on an ORM thread. The loop opens none."""
    opened = []

    def count(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS:
            opened.append(threading.current_thread().name)

    connections[ALIAS].close()
    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True), TestClient(_auth_api()) as client:
        # The first read of a loop reads the state of a Django connection, and closes that connection.
        assert client.get("/warm-up").status_code == 200
        connection_created.connect(count)
        try:
            me = _me(client, users["active"])
        finally:
            connection_created.disconnect(count)
    concurrency.check_pool_environment()

    assert me == {"username": "ada", "is_user": True}
    assert opened == []


@pytest.mark.parametrize("case", ["active", "inactive", "deleted"])
def test_auser_gives_the_user_of_the_thread_path(users, case, capfd):
    # The token of the deleted case names a user that is not in the table.
    token_user = get_user_model()(pk=10_000, username="gone") if case == "deleted" else users[case]

    with TestClient(_auth_api()) as client:
        threads = _me(client, token_user)
    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True), TestClient(_auth_api()) as client:
        loop = _me(client, token_user)
    concurrency.check_pool_environment()

    assert loop == threads
    assert loop == ({"username": "ada", "is_user": True} if case == "active" else {"username": None, "is_user": False})
    # The backend reports an error of the load and gives no user. A missing user is not an error.
    assert "Error loading user" not in capfd.readouterr().err


def test_auser_asks_a_manager_that_builds_its_own_queryset(users, monkeypatch):
    """Bolt does not compile the statement of such a manager one time, so its load stays on the ORM pool."""
    user_model = get_user_model()
    manager = _FilteredUserManager()
    manager.model = user_model
    # ``Model._default_manager`` reads this value of the model options.
    monkeypatch.setitem(user_model._meta.__dict__, "default_manager", manager)
    staff = user_model.objects.create(username="staff", is_staff=True)

    with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True), TestClient(_auth_api()) as client:
        hidden = _me(client, staff)
        shown = _me(client, users["active"])
    concurrency.check_pool_environment()

    assert hidden == {"username": None, "is_user": False}
    assert shown == {"username": "ada", "is_user": True}


def test_a_dead_connection_fails_no_request(on_loop):
    """A database restart ends the idle connections of the loop. The next read opens a new one."""
    with TestClient(_api()) as client:
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
        connections[ALIAS].close()
        assert terminate_backends(on_loop.params, on_loop.application_name) >= 1

        response = client.get("/authors")

    assert response.status_code == 200, response.text
    assert response.json() == ["Ada", "Bob", "Cy"]


def test_an_idle_connection_closes_and_the_next_read_opens_one(on_loop, monkeypatch):
    """A burst must not leave its connections open for the life of the server."""
    monkeypatch.setattr(async_orm, "_idle_seconds", 0.2)
    with TestClient(_api()) as client:
        assert client.get("/two-at-once").status_code == 200
        connections[ALIAS].close()

        on_loop.wait_for_backends(0)
        after = client.get("/authors")

    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_closed_client_leaves_no_connection_open(on_loop):
    with TestClient(_api()) as client:
        assert client.get("/authors").status_code == 200
        connections[ALIAS].close()
        # The one connection that stays is the loop connection.
        on_loop.wait_for_backends(1)

    on_loop.wait_for_backends(0)


def _loop_log(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "django_bolt.async_orm"]


def test_a_log_line_tells_where_the_reads_of_a_database_run(on_loop, caplog):
    caplog.set_level(logging.INFO, logger="django_bolt.async_orm")
    with TestClient(_api()) as client:
        assert client.get("/authors").status_code == 200
        assert client.get("/authors").status_code == 200

    assert _loop_log(caplog) == [f"The async ORM reads of the database {ALIAS!r} run on the event loop."]


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True}], indirect=True, ids=["server_side_binding"])
def test_a_database_with_server_side_binding_reads_on_the_loop(on_loop, caplog):
    caplog.set_level(logging.INFO, logger="django_bolt.async_orm")
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()

    assert _built_on_the_handler_thread(threads), threads
    assert _loop_log(caplog) == [f"The async ORM reads of the database {ALIAS!r} run on the event loop."]


def test_a_database_with_autocommit_off_reads_on_the_orm_pool(on_loop, monkeypatch, caplog):
    """Each read of a thread is then in the transaction of that thread."""
    monkeypatch.setitem(connections.settings[ALIAS], "AUTOCOMMIT", False)
    caplog.set_level(logging.INFO, logger="django_bolt.async_orm")
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()

    assert _built_on_orm_threads(threads), threads
    assert _loop_log(caplog) == [
        f"The async ORM reads of the database {ALIAS!r} use the ORM thread pool: AUTOCOMMIT is off."
    ]


@pytest.fixture
def assumed_role(postgres_database):
    """A role with no login, which a connection takes with ``SET ROLE``."""
    role = psycopg.sql.Identifier(f"bolt_role_{secrets.token_hex(4)}")
    with psycopg.connect(**postgres_database, autocommit=True) as admin:
        admin.execute(psycopg.sql.SQL("CREATE ROLE {}").format(role))
    try:
        with psycopg.connect(**postgres_database, autocommit=True) as admin:
            admin.execute(psycopg.sql.SQL("GRANT ALL ON SCHEMA public TO {}").format(role))
        yield role.as_string()
    finally:
        # A role is in each database of the server. It must not stay after a failed test.
        with psycopg.connect(**postgres_database, autocommit=True) as admin:
            admin.execute(psycopg.sql.SQL("DROP OWNED BY {}").format(role))
            admin.execute(psycopg.sql.SQL("DROP ROLE {}").format(role))


def test_a_loop_connection_has_the_role_of_assume_role(assumed_role, postgres_database, monkeypatch, django_db_blocker):
    """The role sets what a query can read. A read on the event loop must not have more access than a thread has."""
    role = assumed_role.strip('"')
    with _setting_on(postgres_database, monkeypatch, django_db_blocker, {"assume_role": role}):
        on_a_thread = _probes().annotate(who=RawSQL("current_user", [])).get(label="a").who
        with TestClient(_api()) as client:
            on_the_loop = client.get("/current-user").json()

    assert on_a_thread == role
    assert on_the_loop == {"who": role}


@pytest.mark.parametrize("method", sorted(OWN_METHODS))
def test_a_queryset_class_with_its_own_method_runs_it(on_loop, method):
    expected = _with_the_setting_off(_api, f"/own-method/{method}")
    assert expected == {"calls": [method.removesuffix("_with_rows")]}

    with TestClient(_api()) as client:
        response = client.get(f"/own-method/{method}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


@pytest.mark.parametrize("read", sorted(ORDER_HOOK_READS))
def test_a_queryset_class_whose_order_by_queries_reads_on_a_thread(on_loop, read):
    """``first``, ``last`` and ``get`` of Django call ``order_by`` of the class. Sync code cannot query on the event loop."""
    expected = _with_the_setting_off(_api, f"/order-hook/{read}")
    assert expected == {"name": {"afirst": "Ada", "alast": "Cy", "aget": "Bob"}[read]}

    with TestClient(_api()) as client:
        response = client.get(f"/order-hook/{read}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_an_iterator_reads_where_the_code_that_reads_it_is(on_loop):
    """The iterator is made with no execute wrapper, and read under one. A read under a wrapper uses a thread."""
    with TestClient(_api()) as client:
        response = client.get("/iterator-before-a-wrapper")

    assert response.status_code == 200, response.text
    built_on = response.json()["built_on"]
    assert len(built_on) == 2
    assert all(name.startswith(ORM_THREAD) for name in built_on), built_on


@pytest.mark.parametrize("name", sorted(ITERABLE_CLASSES))
def test_an_iterable_class_that_is_not_of_django_runs_on_a_thread(on_loop, name):
    """Such a class can query while it builds the rows. Only a thread can run it."""
    expected = _with_the_setting_off(_api, f"/iterable-class/{name}")
    assert expected == {"querying": ["Ada"], "cloning": [[]]}[name]

    with TestClient(_api()) as client:
        response = client.get(f"/iterable-class/{name}")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_a_model_whose_rows_need_a_query_reads_on_a_thread(on_loop):
    """A receiver, a ``from_db`` method or a field converter can query for each row. The event loop cannot."""
    built = []

    def count_authors(sender: Any, instance: Any, **kwargs: Any) -> None:
        built.append(threading.current_thread().name)
        instance.authors = Author.objects.using(ALIAS).count()

    post_init.connect(count_authors, sender=LoopProbe)
    try:
        with TestClient(_api()) as client:
            first = client.get("/threads")
            builds_of_the_first_request = len(built)
            built.clear()
            second = client.get("/threads")
    finally:
        post_init.disconnect(count_authors, sender=LoopProbe)

    assert first.status_code == 200, first.text
    assert _built_on_orm_threads(first.json()), first.json()
    assert _built_on_orm_threads(second.json()), second.json()
    # ``/threads`` builds two rows and then one row. The first read started on the event loop and stopped at
    # its first row. A read of this model then starts on a thread.
    assert builds_of_the_first_request == 4
    assert len(built) == 3
    assert all(name.startswith(ORM_THREAD) for name in built), built


def test_a_read_that_waits_gets_the_next_free_connection(on_loop, monkeypatch, one_statement_for_each_connection):
    """A task that reads again at once must not take the connection before the read that waits for it."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with override_settings(BOLT_ORM_POOL_STATS=True), TestClient(_api()) as client:
        response = client.get("/greedy-and-other")

    assert response.status_code == 200, response.text
    assert response.json() == {"queued": 1, "order": ["first", "waiting", "repeat"]}


def test_a_read_that_waits_opens_a_connection_when_the_one_in_use_closes(
    on_loop, monkeypatch, one_statement_for_each_connection
):
    """The one connection is too old when its read gives it back, so it closes. Its place goes to the read that waits."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setattr(async_orm, "_lifetime_seconds", 0.01)
    monkeypatch.setattr(async_orm, "_acquire_seconds", 3.0)
    with TestClient(_api(), raise_server_exceptions=False) as client:
        response = client.get("/two-at-once")

    assert response.status_code == 200, response.text
    first, second = response.json()
    assert first != second


def test_a_read_that_stops_while_its_connection_opens_leaves_no_connection(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/cancelled-open")
    connections[ALIAS].close()

    assert response.json() == {"cancelled": True, "after": ["Ada"]}
    on_loop.wait_for_backends(0)


@pytest.mark.parametrize("on_loop", [{"pool": {"min_size": 1, "max_size": 2}}], indirect=True, ids=["django_pool"])
def test_a_database_with_the_connection_pool_of_django_reads_on_the_event_loop(on_loop):
    """A loop connection is not a connection of that pool: the pool wants each connection back."""
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()
        many = client.get("/many-at-once/4").json()

    assert _built_on_the_handler_thread(threads), threads
    assert many == {"connections": 4}


def _check_large_result(size: str) -> None:
    expected = _digest(list(_large_values(size)))
    assert expected["rows"] == 27

    with TestClient(_api()) as client:
        response = client.get(f"/large-result/{size}")
        after = client.get("/authors")

    assert response.status_code == 200, response.text
    assert response.json() == expected
    assert after.json() == ["Ada", "Bob", "Cy"]


@pytest.mark.parametrize("size", sorted(RESULT_SIZES))
def test_a_result_larger_than_the_read_buffer_has_each_row(on_loop, size):
    """The socket can hold more data than one read takes. No event of the socket then tells of the rest."""
    _check_large_result(size)


def test_a_result_that_comes_in_many_parts_has_each_row(on_loop_through_a_slow_link):
    _check_large_result("many-buffers")


def test_a_statement_larger_than_the_socket_buffer_reaches_the_database(on_loop_through_a_slow_link):
    with TestClient(_api()) as client:
        response = client.get("/large-statement")
        after = client.get("/authors")

    assert response.status_code == 200, response.text
    assert response.json() == {"length": LARGE_STATEMENT}
    assert after.json() == ["Ada", "Bob", "Cy"]


@pytest.mark.parametrize("name", sorted(ERROR_QUERIES))
def test_a_database_error_has_the_fields_of_the_error_of_the_sync_orm(on_loop, name):
    with pytest.raises(Exception) as sync_error:  # noqa: PT011
        list(ERROR_QUERIES[name]())
    expected = _error_outcome(sync_error.value)
    assert expected["module"] == "django.db.utils"
    assert expected["sqlstate"] == {"cast": "22P02", "syntax": "42601", "custom": "22B99"}[name]
    assert expected["error"] == {"cast": "DataError", "syntax": "ProgrammingError", "custom": "DataError"}[name]

    with TestClient(_api()) as client:
        response = client.get(f"/error/{name}")
        after = client.get("/authors")

    assert response.status_code == 200, response.text
    assert response.json() == expected
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_notice_of_the_server_does_not_stop_the_query(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/notice")

    assert response.status_code == 200, response.text
    assert response.json() == {"value": 7}


PROGRAMMING_ERROR = {"module": "django.db.utils", "error": "ProgrammingError"}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("copy", {**PROGRAMMING_ERROR, "message": "COPY cannot be used with this method; use copy() instead"}),
        ("no-rows", PROGRAMMING_ERROR),
        ("empty", PROGRAMMING_ERROR),
        # The server refuses a string with two statements, as for psycopg in the pipeline mode.
        ("two", {**PROGRAMMING_ERROR, "message": "cannot insert multiple commands into a prepared statement"}),
        ("second-fails", {**PROGRAMMING_ERROR, "message": "cannot insert multiple commands into a prepared statement"}),
    ],
)
def test_a_statement_that_is_not_one_select_gives_the_outcome_of_psycopg(on_loop, monkeypatch, name, expected):
    # With one connection, the read after the statement needs the connection of the statement, or a new one.
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get(f"/statement/{name}")
        after = client.get("/authors")

    assert response.status_code == 200, response.text
    outcome = response.json()
    # psycopg and Rust name the result of a statement with no rows in different words.
    assert {key: outcome[key] for key in expected} == expected
    assert after.json() == ["Ada", "Bob", "Cy"]


def _terminate_the_backend_that_sleeps(db: LoopDb) -> None:
    """Wait until a backend of the test runs ``pg_sleep``, then end it."""
    deadline = time.monotonic() + 10
    with psycopg.connect(**db.params, autocommit=True) as admin:
        while time.monotonic() < deadline:
            killed = admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE application_name = %s AND state = 'active' AND query LIKE '%%pg_sleep%%'",
                (db.application_name,),
            ).fetchall()
            if killed:
                return
            time.sleep(0.02)


def test_a_connection_that_dies_during_a_query_fails_the_read_and_not_the_next_read(on_loop):
    """The database can have run the statement, so the pool does not send it again."""
    with TestClient(_api()) as client:
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
        connections[ALIAS].close()

        killer = threading.Thread(target=_terminate_the_backend_that_sleeps, args=(on_loop,))
        killer.start()
        try:
            response = client.get("/slow-read-outcome")
        finally:
            killer.join()
        after = client.get("/authors")

    assert response.json() == {"module": "django.db.utils", "error": "OperationalError"}
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_a_connection_that_dies_fails_each_read_in_flight_on_it(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
        connections[ALIAS].close()

        killer = threading.Thread(target=_terminate_the_backend_that_sleeps, args=(on_loop,))
        killer.start()
        try:
            response = client.get("/two-slow-reads-outcome")
        finally:
            killer.join()
        after = client.get("/authors")

    assert response.json() == [{"module": "django.db.utils", "error": "OperationalError"}] * 2
    assert after.json() == ["Ada", "Bob", "Cy"]


def test_two_iterators_of_one_queryset_read_the_rows_one_time(on_loop):
    with TestClient(_api()) as client:
        response = client.get("/two-iterators")

    assert response.json() == {"rows": 3, "same_objects": True}


def test_a_read_uses_one_database_when_the_router_gives_another_for_each_call(on_loop):
    """The pool, the statement and the instances of one read must be of one database."""
    with override_settings(DATABASE_ROUTERS=[_AnotherDatabaseForEachCall()]), TestClient(_api()) as client:
        response = client.get("/routed")

    assert response.status_code == 200, response.text
    assert response.json() == {"databases": [ALIAS, ALIAS], "labels": ["a", "b"]}


def test_a_read_uses_a_thread_when_its_new_connection_has_an_execute_wrapper(on_loop):
    """A receiver can add its wrapper after the first connection of the loop. The loop cannot call a wrapper around a query."""
    seen = []
    armed = []

    def record(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        seen.append(sql)
        return execute(sql, params, many, context)

    def install(sender: Any, connection: Any, **kwargs: Any) -> None:
        if connection.alias == ALIAS and armed:
            connection.execute_wrappers.append(record)

    connection_created.connect(install)
    try:
        with TestClient(_api()) as client:
            # The loop opens its first connection, with no wrapper.
            assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
            armed.append(True)
            # Two reads at one time need a second connection. That connection gets the wrapper.
            first, second = client.get("/two-at-once").json()
            later = client.get("/threads").json()
            connections[ALIAS].close()
    finally:
        connection_created.disconnect(install)

    assert first != second
    # The read that could not use its new loop connection ran on a thread, with the wrapper around its query.
    assert any("pg_backend_pid" in sql for sql in seen), seen
    assert _built_on_orm_threads(later), later


def _wait_for_a_backend_that_sleeps(db: LoopDb) -> None:
    deadline = time.monotonic() + 10
    with psycopg.connect(**db.params, autocommit=True) as admin:
        while time.monotonic() < deadline:
            sleeping = admin.execute(
                "SELECT 1 FROM pg_stat_activity"
                " WHERE application_name = %s AND state = 'active' AND query LIKE '%%pg_sleep%%'",
                (db.application_name,),
            ).fetchall()
            if sleeping:
                return
            time.sleep(0.02)
    raise AssertionError("no backend of the test runs pg_sleep")


def test_a_client_that_closes_does_not_stop_the_read_of_another_client(on_loop):
    """The test clients of one process use the same worker threads, and thus the same loop connections."""
    outcome = []
    with TestClient(_api()) as busy:
        reader = threading.Thread(target=lambda: outcome.append(busy.get("/nap/700").json()), daemon=True)
        reader.start()
        _wait_for_a_backend_that_sleeps(on_loop)
        with TestClient(_api()):
            pass
        reader.join(timeout=10)
        finished = not reader.is_alive()
        connections[ALIAS].close()

    assert finished, "the read of the open client got no result"
    assert isinstance(outcome[0]["pid"], int), outcome


@pytest.mark.parametrize("on_loop_through_a_slow_link", [1.0], indirect=True, ids=["slow_connect"])
def test_a_cancel_request_that_does_not_end_closes_its_connection(on_loop_through_a_slow_link, monkeypatch, caplog):
    """libpq sets no time limit for a cancel request. A request that hangs would keep the connection out of use."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    # The relay holds each new connection for 1 second, and a cancel request is a new connection.
    monkeypatch.setattr(async_orm, "_CANCEL_SECONDS", 0.2)
    caplog.set_level(logging.WARNING, logger="django_bolt.async_orm")
    with TestClient(_api()) as client:
        response = client.get("/cancel-request-that-does-not-end")

    assert response.status_code == 200, response.text
    assert response.json() == {"same_connection": False}
    assert "The cancel request of a loop query did not end in 0.2 seconds. Its connection closes." in caplog.messages


@pytest.mark.parametrize("on_loop", [{"cursor_factory": psycopg.ClientCursor}], indirect=True, ids=["cursor_factory"])
def test_a_database_with_a_cursor_factory_reads_on_the_orm_pool(on_loop, caplog):
    """Django then makes cursors of that class, and not of its own class."""
    caplog.set_level(logging.INFO, logger="django_bolt.async_orm")
    with TestClient(_api()) as client:
        threads = client.get("/threads").json()

    assert _built_on_orm_threads(threads), threads
    assert _loop_log(caplog) == [
        f"The async ORM reads of the database {ALIAS!r} use the ORM thread pool: OPTIONS has a cursor_factory."
    ]


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("source", ["options", "receiver"])
def test_custom_row_factory_changes_models_and_projections(on_loop, source, monkeypatch):
    seen = []

    def factory(cursor):
        names = [column.name for column in cursor.description or ()]
        if "name" not in names:
            return tuple

        def make_row(values):
            data = list(values)
            i = names.index("name")
            seen.append(data[i])
            data[i] = f"wrapped:{data[i]}"
            return tuple(data)

        return make_row

    def install(sender, connection, **kwargs):
        if connection.alias == ALIAS:
            connection.connection.row_factory = factory

    api = BoltAPI()

    @api.get("/factory")
    async def names():
        rows = Author.objects.using(ALIAS).order_by("pk")
        first = await rows.aget(name="Ada")
        values = [value async for value in rows.values_list("name", flat=True)]
        return {"model": first.name, "values": values}

    if source == "options":
        monkeypatch.setitem(connections.settings[ALIAS]["OPTIONS"], "row_factory", factory)
    else:
        connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/factory")
        assert response.status_code == 200, response.text
        assert response.json() == {"model": "wrapped:Ada", "values": ["wrapped:Ada", "wrapped:Bob", "wrapped:Cy"]}
        assert seen == ["Ada", "Ada", "Bob", "Cy"]
    finally:
        connection_created.disconnect(install)


@pytest.mark.parametrize("hook", ["execute", "proxy", "instance", "fetchmany"])
def test_connection_receiver_can_change_which_rows_a_cursor_returns(on_loop, hook):
    def install(sender, connection, **kwargs):
        if connection.alias != ALIAS:
            return
        db = connection.connection
        original = db.cursor_factory

        def rewrite(execute, sql, params=None, **kwargs):
            if params and tuple(params) == ("Ada",):
                params = ("Bob",)
            return execute(sql, params, **kwargs)

        class Custom(original):
            def execute(self, *args, **kwargs):
                return rewrite(super().execute, *args, **kwargs)

        class Proxy:
            def __init__(self, *args, **kwargs):
                self.cursor = Custom(*args, **kwargs)

            def __getattr__(self, name):
                if name == "row_factory":
                    raise AttributeError(name)
                return getattr(self.cursor, name)

        class Fetch(original):
            def fetchmany(self, *args, **kwargs):
                rows = super().fetchmany(*args, **kwargs)
                return [tuple("Bob" if value == "Ada" else value for value in row) for row in rows]

        def changed(*args, **kwargs):
            cursor = original(*args, **kwargs)
            execute = cursor.execute
            cursor.execute = lambda *a, **kw: rewrite(execute, *a, **kw)
            return cursor

        db.cursor_factory = {"execute": Custom, "proxy": Proxy, "instance": changed, "fetchmany": Fetch}[hook]

    api = BoltAPI()

    @api.get("/cursor")
    async def read():
        return {"name": (await Author.objects.using(ALIAS).aget(name="Ada")).name}

    connection_created.connect(install)
    try:
        with TestClient(api) as client:
            response = client.get("/cursor")
        assert response.status_code == 200, response.text
        assert response.json() == {"name": "Bob"}
    finally:
        connection_created.disconnect(install)


def test_auser_gives_a_user_whose_model_queries_when_it_builds_an_instance(users):
    """Without the thread, the load fails, and the backend then gives no user for a valid token."""
    user_model = get_user_model()

    def count_groups(sender: Any, instance: Any, **kwargs: Any) -> None:
        instance.groups_in_the_database = Group.objects.count()

    post_init.connect(count_groups, sender=user_model)
    try:
        with override_settings(BOLT_ASYNC_ORM_ON_LOOP=True), TestClient(_auth_api()) as client:
            assert client.get("/warm-up").status_code == 200
            first = _me(client, users["active"])
            second = _me(client, users["active"])
    finally:
        post_init.disconnect(count_groups, sender=user_model)
        concurrency.check_pool_environment()

    assert first == second == {"username": "ada", "is_user": True}


def test_a_read_that_sync_code_runs_in_its_transaction_has_the_rows_of_the_transaction(on_loop):
    """``async_to_sync`` runs the coroutine on the event loop, and the thread that called it has the transaction."""
    expected = _with_the_setting_off(_api, "/thread-transaction")
    assert expected == ["Uncommitted"]

    with TestClient(_api()) as client:
        response = client.get("/thread-transaction")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_a_returned_queryset_that_has_its_rows_sends_no_query(on_loop):
    """The handler read the rows and changed them. The response has the rows of the handler."""
    with TestClient(_api()) as client:
        response = client.get("/returned-with-its-rows")

    assert response.status_code == 200, response.text
    assert response.json() == [{"label": "A"}, {"label": "B"}]


def test_debug_logs_a_statement_that_psycopg_cannot_build_as_django_logs_it(on_loop):
    """Each connection keeps its last statement. The log must not show the statement of an earlier query."""
    with override_settings(DEBUG=True):
        with CaptureQueriesContext(connections[ALIAS]) as captured, pytest.raises(Exception) as sync_error:  # noqa: PT011
            Author.objects.using(ALIAS).filter(name="a\x00b").exists()
        expected = {"error": type(sync_error.value).__qualname__, "sql": captured[-1]["sql"]}
        assert expected["error"] == "DataError"
        # Django 6.1 logs the statement and its parameters. The versions before log no statement.
        assert expected["sql"] is None or expected["sql"].startswith("QUERY = ")

        with TestClient(_api()) as client:
            response = client.get("/query-log-of-a-statement-with-no-sql")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_a_tool_that_replaces_the_execute_of_the_cursor_wrapper_gets_each_statement(on_loop, monkeypatch):
    """An APM tool replaces ``CursorWrapper.execute``. Django does not read what that method returns."""
    statements = []
    django_execute = CursorWrapper.execute

    def traced(self: CursorWrapper, sql: str, params: Any = None) -> None:
        statements.append(sql)
        django_execute(self, sql, params)

    with TestClient(_api()) as client:
        assert client.get("/authors").status_code == 200
        with monkeypatch.context() as patch:
            patch.setattr(CursorWrapper, "execute", traced)
            threads = client.get("/threads")

    assert threads.status_code == 200, threads.text
    assert _built_on_the_handler_thread(threads.json()), threads.json()
    assert len(statements) == 2, statements
    assert all(statement.startswith('SELECT "django_bolt_loopprobe"."id"') for statement in statements)


def test_a_tool_that_sends_no_statement_gives_an_error_and_not_the_rows_of_an_earlier_read(on_loop, monkeypatch):
    def blocked(self: CursorWrapper, sql: str, params: Any = None) -> None:
        """A replacement of ``CursorWrapper.execute`` that does not call it."""

    with TestClient(_api()) as client:
        # The one connection of the loop has the result of this read.
        assert client.get("/authors").json() == ["Ada", "Bob", "Cy"]
        with monkeypatch.context() as patch:
            patch.setattr(CursorWrapper, "execute", blocked)
            response = client.get("/connect-error")
        after = client.get("/authors")

    assert response.json() == {"module": "django.db.utils", "error": "ProgrammingError"}
    assert after.json() == ["Ada", "Bob", "Cy"]


@pytest.mark.parametrize("on_loop_through_a_slow_link", [0.3], indirect=True, ids=["slow_connect"])
def test_a_cancel_request_that_comes_late_does_not_stop_the_next_query(on_loop_through_a_slow_link, monkeypatch):
    """The request names a connection, not a query. The pool keeps the connection until the request ended."""
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/late-cancel-request")

    assert response.status_code == 200, response.text
    assert response.json() == {"next": "ok"}


@pytest.fixture
def sentry_spans():
    """Start Sentry with its Django integration, and give the spans that it sends."""
    spans: list[dict[str, Any]] = []

    class Recorder(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            for item in envelope.items:
                if item.headers["type"] == "span":
                    spans.extend(item.payload.json["items"])

    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    with sentry_sdk.Client(
        dsn="http://key@localhost/1",
        traces_sample_rate=1.0,
        transport=Recorder,
        default_integrations=False,
        integrations=[DjangoIntegration()],
        # Only the tests are the app. A local Python installation can put contextlib inside the repository.
        project_root=str(Path(__file__).resolve().parents[1]),
    ) as client:
        # Close the client after the test. Its span thread uses the random state that Hypothesis checks.
        scope.set_client(client)
        try:
            yield spans
        finally:
            scope.set_client(previous)


def _sentry_api() -> BoltAPI:
    api = BoltAPI()

    @api.get("/slow")
    async def slow():
        probes = LoopProbe.objects.using(ALIAS).filter(label="a")
        with sentry_sdk.start_span(name="request"):
            probe = await probes.annotate(nap=RawSQL("(SELECT 1 FROM pg_sleep(0.2))", [])).aget()
        return {"label": probe.label, "built_on": probe.built_on}

    @api.get("/failed")
    async def failed():
        with sentry_sdk.start_span(name="request"):
            try:
                await LoopProbe.objects.using(ALIAS).annotate(bad=RawSQL("bolt_fail()", [])).aget(label="a")
            except Exception as error:
                return _error_outcome(error)
        return {}

    return api


def _query_spans(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sentry_sdk.flush()
    return [span for span in spans if span["name"].startswith("SELECT")]


def test_sentry_gets_the_time_of_a_loop_query(on_loop, sentry_spans):
    """Sentry makes its span in ``CursorWrapper.execute``, which returns before a loop query runs."""
    with TestClient(_sentry_api()) as client:
        response = client.get("/slow")

    assert response.status_code == 200, response.text
    assert response.json()["built_on"] != ORM_THREAD
    (span,) = _query_spans(sentry_spans)
    assert span["name"].startswith('SELECT "django_bolt_loopprobe"."id"'), span
    assert span["end_timestamp"] - span["start_timestamp"] >= 0.2, span
    assert span["status"] == "ok", span
    assert span["attributes"]["sentry.origin"]["value"] == DjangoIntegration.origin_db
    assert span["attributes"]["db.system.name"]["value"] == "postgresql"
    assert span["attributes"]["db.namespace"]["value"] == on_loop.params["dbname"]
    # The source of the query is the handler. A query of a thread has no frame of the handler.
    assert span["attributes"]["code.namespace"]["value"] == __name__, span
    assert span["attributes"]["code.function"]["value"] == "slow", span


def test_sentry_gets_the_database_error_of_a_loop_query(on_loop, sentry_spans):
    with TestClient(_sentry_api()) as client:
        response = client.get("/failed")

    assert response.json()["module"] == "django.db.utils", response.text
    (span,) = _query_spans(sentry_spans)
    assert "bolt_fail()" in span["name"], span
    assert span["status"] == "error", span


def test_the_debug_toolbar_records_each_async_read_with_the_setting_on(on_loop, toolbar_settings):  # noqa: F811
    """Debug Toolbar runs on the loop so reads take the same loop path as production and still appear in SQLPanel."""
    from debug_toolbar.store import get_store  # noqa: PLC0415 - needs debug_toolbar in INSTALLED_APPS

    api = BoltAPI(django_middleware=TOOLBAR)

    @api.get("/reads")
    async def reads():
        handler_thread = threading.current_thread().name
        probes = LoopProbe.objects.using(ALIAS)
        first = await probes.aget(label="a")
        items = [probe async for probe in probes.order_by("label")]
        chunks = [probe.label async for probe in probes.order_by("label").aiterator()]
        count = await probes.acount()
        # A write still runs on the lane where SQLPanel wrapped the connection,
        # so both loop reads and thread writes appear in the same SQLPanel.
        created = await probes.acreate(label="c")
        try:
            return {
                "handler_thread": handler_thread,
                "first": first.label,
                "first_thread": first.built_on,
                "labels": [p.label for p in items],
                "item_threads": [p.built_on for p in items],
                "chunks": chunks,
                "count": count,
            }
        finally:
            await probes.filter(pk=created.pk).adelete()

    with TestClient(api) as client:
        response = client.get("/reads")

    assert response.status_code == 200, response.text
    body = response.json()
    handler_thread = body["handler_thread"]
    assert body["first"] == "a"
    assert body["first_thread"] == handler_thread, body
    assert body["labels"] == ["a", "b"]
    assert body["item_threads"] == [handler_thread, handler_thread], body
    assert body["chunks"] == ["a", "b"]
    assert body["count"] == 2
    stats = get_store().panel(response.headers["djdt-request-id"], "SQLPanel")
    queries = [query["sql"] for query in stats["queries"] if "django_bolt_loopprobe" in query["sql"]]
    # 4 reads (aget, async for, aiterator DECLARE, acount) + 1 INSERT + 1 DELETE = 6
    assert len(queries) == 6, stats["queries"]
    assert {query["alias"] for query in stats["queries"]} == {ALIAS}


@pytest.mark.django_db(transaction=True)
def test_default_django_middleware_stack_runs_reads_on_the_loop(on_loop):
    """Built-in Django middleware (including Session, Auth, Messages) keeps async ORM reads on WorkerLoop."""
    default_mw = [
        "django.middleware.security.SecurityMiddleware",
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
        "django.middleware.clickjacking.XFrameOptionsMiddleware",
    ]
    api = BoltAPI(django_middleware=default_mw)

    @api.get("/read")
    async def read_only():
        handler_thread = threading.current_thread().name
        first = await LoopProbe.objects.using(ALIAS).aget(label="a")
        return {"handler": handler_thread, "built_on": first.built_on, "label": first.label}

    @api.get("/session-write")
    async def session_write(request: Request):
        handler_thread = threading.current_thread().name
        first = await LoopProbe.objects.using(ALIAS).aget(label="a")
        await request.session.aset("seen", first.label)
        return {"handler": handler_thread, "built_on": first.built_on, "seen": await request.session.aget("seen")}

    @api.get("/session-read")
    async def session_read(request: Request):
        return {"seen": await request.session.aget("seen")}

    with TestClient(api) as client:
        r1 = client.get("/read")
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["built_on"] == b1["handler"], b1
        assert b1["label"] == "a"

        r2 = client.get("/session-write")
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["built_on"] == b2["handler"], b2
        assert b2["seen"] == "a"

        r3 = client.get("/session-read")
        assert r3.status_code == 200, r3.text
        assert r3.json() == {"seen": "a"}


def test_async_only_django_middleware_keeps_reads_on_the_loop(on_loop):
    """Async-only Django middleware stays on WorkerLoop and preserves request.state and ContextVar."""
    import contextvars  # noqa: PLC0415

    from asgiref.sync import iscoroutinefunction, markcoroutinefunction  # noqa: PLC0415

    from django_bolt.middleware import DjangoMiddleware  # noqa: PLC0415

    ctx_tenant: contextvars.ContextVar[str] = contextvars.ContextVar("test_mw_tenant", default="")

    class AsyncTenantMiddleware:
        sync_capable = False
        async_capable = True

        def __init__(self, get_response):
            self.get_response = get_response
            if iscoroutinefunction(get_response):
                markcoroutinefunction(self)

        async def __call__(self, request):
            tenant = request.META.get("HTTP_X_TENANT", "acme")
            request.tenant = tenant
            token = ctx_tenant.set(tenant)
            try:
                return await self.get_response(request)
            finally:
                ctx_tenant.reset(token)

    for mw in (
        [DjangoMiddleware(AsyncTenantMiddleware)],
        [DjangoMiddlewareStack([AsyncTenantMiddleware])],
    ):
        api = BoltAPI(middleware=mw)

        @api.get("/probe")
        async def probe(request: Request):
            handler_thread = threading.current_thread().name
            row = await LoopProbe.objects.using(ALIAS).aget(label="a")
            return {
                "handler": handler_thread,
                "built_on": row.built_on,
                "state_tenant": request.state.get("tenant"),
                "ctx_tenant": ctx_tenant.get(),
            }

        with TestClient(api) as client:
            resp = client.get("/probe", headers={"X-Tenant": "globex"})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["built_on"] == data["handler"], (mw, data)
            assert data["state_tenant"] == "globex", (mw, data)
            assert data["ctx_tenant"] == "globex", (mw, data)


@pytest.mark.django_db(transaction=True)
def test_debug_toolbar_with_default_django_middleware_and_request_panel(on_loop, toolbar_settings):  # noqa: F811
    """Dev config (default 7 Django middlewares + Debug Toolbar + RequestPanel) keeps reads on WorkerLoop."""
    from debug_toolbar.store import get_store  # noqa: PLC0415

    dev_mw = [
        "django.middleware.security.SecurityMiddleware",
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
        "django.middleware.clickjacking.XFrameOptionsMiddleware",
        *TOOLBAR,
    ]
    panels = [
        "debug_toolbar.panels.history.HistoryPanel",
        "debug_toolbar.panels.request.RequestPanel",
        "debug_toolbar.panels.sql.SQLPanel",
    ]
    with override_settings(DEBUG_TOOLBAR_PANELS=panels):
        api = BoltAPI(django_middleware=dev_mw)

        @api.get("/set-session")
        async def set_session(request: Request):
            await request.session.aset("role", "dev")
            return {"ok": True}

        @api.get("/reads")
        async def reads():
            handler_thread = threading.current_thread().name
            first = await LoopProbe.objects.using(ALIAS).aget(label="a")
            return {"handler": handler_thread, "built_on": first.built_on, "label": first.label}

        with TestClient(api) as client:
            assert client.get("/set-session").status_code == 200
            # Request has a session cookie that the handler does NOT read; RequestPanel reads dict(request.session).
            response = client.get("/reads")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["built_on"] == body["handler"], body
    assert body["label"] == "a"
    stats = get_store().panel(response.headers["djdt-request-id"], "SQLPanel")
    queries = [query["sql"] for query in stats["queries"] if "django_bolt_loopprobe" in query["sql"]]
    assert len(queries) == 1, stats["queries"]


@pytest.mark.parametrize("method", ["earliest", "latest"])
def test_date_ordering_matches_django_for_projections_slices_and_empty_queries(on_loop, method):
    api = BoltAPI()

    @api.get("/ordered")
    async def ordered():
        outcomes = {}
        for name, make in ONE_ROW_QUERIES.items():
            read = getattr(make(), "a" + method)
            outcomes[name] = await _one_row_outcome_async(lambda read=read: read("pk"))
        outcomes["no_fields"] = await _one_row_outcome_async(getattr(_probes(), "a" + method))
        return outcomes

    expected = {
        name: _one_row_outcome(lambda make=make: getattr(make(), method)("pk"))
        for name, make in ONE_ROW_QUERIES.items()
    }
    expected["no_fields"] = _one_row_outcome(getattr(_probes(), method))
    with TestClient(api) as client:
        response = client.get("/ordered")

    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_membership_and_bulk_reads_match_django(on_loop):
    def make_api():
        api = BoltAPI()

        @api.get("/reads")
        async def reads():
            probes = _probes().order_by("pk")
            a = await probes.aget(label="a")
            cached = [row async for row in probes]
            keys = [cached[-1].pk, a.pk, a.pk, -1]
            return {
                "cached": await probes.acontains(a),
                "missing": await _probes().acontains(LoopProbe(pk=-1)),
                "wrong_model": await _probes().acontains(Author(pk=a.pk)),
                "unsaved": await _one_row_outcome_async(lambda: probes.acontains(LoopProbe())),
                "values": await _one_row_outcome_async(lambda: probes.values("pk").acontains(a)),
                "sliced": await _one_row_outcome_async(lambda: _probes()[:1].acontains(a)),
                "empty": await probes.ain_bulk([]),
                "ids": [obj.label for obj in (await probes.ain_bulk(keys)).values()],
                "iterator": [obj.label for obj in (await probes.ain_bulk(iter(keys))).values()],
                "unique": sorted(await Tag.objects.using(ALIAS).ain_bulk(field_name="name")),
                "bad_field": await _one_row_outcome_async(lambda: probes.ain_bulk(field_name="label")),
                "bad_slice": await _one_row_outcome_async(lambda: _probes()[:1].ain_bulk()),
            }

        return api

    expected = _with_the_setting_off(make_api, "/reads")
    with TestClient(make_api()) as client:
        response = client.get("/reads")
    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_prefetch_existence_and_unique_bulk_lookup_run_on_loop(on_loop):
    api = BoltAPI()

    @api.get("/exists")
    async def exists():
        # A read on an ORM thread goes into that thread's query log.
        connection = connections[ALIAS]
        posts = _posts().prefetch_related("tags")
        tags = await Tag.objects.using(ALIAS).ain_bulk(["rust", "missing"], field_name="name")
        assert len(connection.queries) == 1
        found = await posts.aexists()
        assert len(connection.queries) == 2
        contains = await posts.acontains(BlogPost(pk=-1))
        assert len(connection.queries) == 3
        return {"exists": found, "contains": contains, "tags": list(tags)}

    with override_settings(DEBUG=True), TestClient(api) as client:
        response = client.get("/exists")
    assert response.status_code == 200, response.text
    assert response.json() == {"exists": True, "contains": False, "tags": ["rust"]}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_unparameterized_statements_keep_psycopg_semantics(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/no-parameters")
    async def no_parameters():
        for params in (None, ()):
            assert await async_orm.fetch(ALIAS, "SELECT 42::int", params) == [(42,)]
            assert await async_orm.fetch(ALIAS, "SELECT 'Å'::text", params) == [("Å",)]
        assert await async_orm.fetch(ALIAS, "SELECT '%%'::text", None) == [("%%",)]
        assert await async_orm.fetch(ALIAS, "SELECT '%%'::text", ()) == [("%",)]
        with pytest.raises(ProgrammingError):
            await async_orm.fetch(ALIAS, "SELECT %s::int", ())
        assert await async_orm.fetch(ALIAS, "SELECT %s::int", (19,)) == [(19,)]
        rows = await async_orm.fetch(
            ALIAS,
            "/* inspect */ SELECT generic_plans + custom_plans FROM pg_prepared_statements "
            "WHERE statement = 'SELECT 42::int' AND left(name, 6) = '_bolt_'",
            None,
        )
        return {"plans": [row[0] for row in rows]}

    with TestClient(api) as client:
        response = client.get("/no-parameters")
    assert response.status_code == 200, response.text
    assert response.json() == {"plans": [2] if connections[ALIAS].features.uses_server_side_binding else []}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_unparameterized_statements_keep_custom_cursor_conversion(on_loop, monkeypatch):
    convert = psycopg.Cursor._convert_query

    def convert_query(cursor, query, params):
        if query == "SELECT 42::int":
            query = "SELECT 84::int"
        return convert(cursor, query, params)

    monkeypatch.setattr(psycopg.Cursor, "_convert_query", convert_query)
    api = BoltAPI()

    @api.get("/custom-conversion")
    async def custom_conversion():
        for params in (None, ()):
            assert await async_orm.fetch(ALIAS, "SELECT 42::int", params) == [(84,)]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/custom-conversion")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}], indirect=True)
def test_client_binding_observes_custom_mogrify(on_loop, monkeypatch):
    original = psycopg.ClientCursor.mogrify

    def replacement(cursor, query, params):
        if query == "SELECT 42::int":
            query = "SELECT 84::int"
        return original(cursor, query, params)

    monkeypatch.setattr(psycopg.ClientCursor, "mogrify", replacement)
    api = BoltAPI()

    @api.get("/custom-mogrify")
    async def changed():
        return {"value": (await async_orm.fetch(ALIAS, "SELECT 42::int", None))[0][0]}

    with TestClient(api) as client:
        response = client.get("/custom-mogrify")
    assert response.status_code == 200, response.text
    assert response.json() == {"value": 84}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_warm_session_observes_live_cursor_conversion(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    convert = psycopg.Cursor._convert_query

    def replacement(cursor, query, params):
        if query.startswith("SELECT 42"):
            query = query.replace("42", "84")
        return convert(cursor, query, params)

    api = BoltAPI()

    @api.get("/custom")
    async def changed():
        sql = "SELECT 42::int"
        sql2 = "SELECT 42::int + %s::int"
        args = [(sql, None), (sql, ()), (sql2, (1,))]

        async def values():
            return [(await async_orm.fetch(ALIAS, s, p))[0][0] for s, p in args]

        before = await values()
        with monkeypatch.context() as patch:
            patch.setattr(psycopg.Cursor, "_convert_query", replacement)
            during = await values()
        after = await values()
        return {"results": [before, during, after]}

    with TestClient(api) as client:
        response = client.get("/custom")
    assert response.status_code == 200, response.text
    assert response.json() == {"results": [[42, 42, 43], [84, 84, 85], [42, 42, 43]]}


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_bound_reads_prepare_by_sql_and_parameter_types_and_evict_on_the_same_session(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    def small_cache(sender, connection, **kwargs):
        if connection.alias == ALIAS:
            connection.connection.prepared_max = 2

    @api.get("/plans")
    async def plans():
        async def statements():
            rows = await async_orm.fetch(
                ALIAS,
                "/* inspect */ SELECT statement, parameter_types::text, generic_plans + custom_plans "
                "FROM pg_prepared_statements WHERE left(name, 6) = '_bolt_' ORDER BY name",
                None,
            )
            return rows

        async def read(value):
            return await async_orm.fetch(ALIAS, "SELECT %s::bigint", (value,))

        assert await read(1) == [(1,)]
        assert await statements() == []
        assert await read(2) == [(2,)]
        assert await read(3) == [(3,)]
        assert await statements() == [("SELECT $1::bigint", "{smallint}", 2)]
        for value in (50000, 50001):
            assert await read(value) == [(value,)]
        assert await read(4) == [(4,)]  # Refresh the smallint entry.
        for value in (2**40, 2**41):
            assert await read(value) == [(value,)]
        return {"plans": await statements()}

    connection_created.connect(small_cache)
    try:
        with TestClient(api) as client:
            assert client.get("/plans").json() == {
                "plans": [["SELECT $1::bigint", "{smallint}", 3], ["SELECT $1::bigint", "{bigint}", 1]]
            }
    finally:
        connection_created.disconnect(small_cache)


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_parameter_buffers_are_isolated_in_a_pipeline_and_errors_are_not_replayed(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    with connections[ALIAS].cursor() as cursor:
        cursor.execute("CREATE SEQUENCE attempts")

    @api.get("/pipeline")
    async def pipeline():
        async def read(index):
            params = {"data": bytes([0, index, 255]), "text": f"café '{index}' %", "empty": None}
            rows = await async_orm.fetch(
                ALIAS, "SELECT %(data)s::bytea, %(text)s::text, %(empty)s::int, %(text)s::text", params
            )
            assert rows == [(params["data"], params["text"], None, params["text"])]

        await asyncio.gather(*(read(i) for i in range(32)))
        sql = "SELECT nextval('attempts') / %s, pg_backend_pid()"
        [(value, pid)] = await async_orm.fetch(ALIAS, sql, [1])
        assert value == 1
        with pytest.raises(DataError):
            await async_orm.fetch(ALIAS, sql, [0])
        # Sequence increments survive errors. Retrying the failed read would give 4.
        [(value, new_pid)] = await async_orm.fetch(ALIAS, sql, [1])
        assert value == 3 and new_pid != pid
        with pytest.raises(ProgrammingError, match="missing_column"):
            await async_orm.fetch(ALIAS, "SELECT missing_column", None)
        qs = _probes().filter(label__in=["a", "b"]).order_by("id")
        return {"labels": [obj.label async for obj in qs.aiterator(chunk_size=1)]}

    with TestClient(api) as client:
        assert client.get("/pipeline").json() == {"labels": ["a", "b"]}


def test_native_loader_preserves_custom_adapters_and_mixed_rows(on_loop, monkeypatch):
    class CustomInt(psycopg.adapt.Loader):
        def load(self, data):
            return f"custom:{int(data)}"

    def install_loader(sender, connection, **kwargs):
        if connection.alias == ALIAS:
            connection.connection.adapters.register_loader("int4", CustomInt)

    api = BoltAPI()
    fetchall = async_orm._Statement.fetchall
    decoded = []

    def record(statement):
        decoded.append(statement.result[0] is None)
        return fetchall(statement)

    monkeypatch.setattr(async_orm._Statement, "fetchall", record)

    @api.get("/types")
    async def read_types():
        rows = await async_orm.fetch(
            ALIAS,
            "SELECT true, false, -32768::int, 'é'::text, NULL::int, 1.5::real",
            None,
        )
        assert rows == [(True, False, "custom:-32768", "é", None, 1.5)]
        rows = await async_orm.fetch(
            ALIAS,
            "SELECT true, false, 32767::smallint, '-9223372036854775808'::bigint, '🦀'::varchar, NULL::text, "
            "1.25::real, '-Infinity'::float8",
            None,
        )
        assert rows == [(True, False, 32767, -(2**63), "🦀", None, 1.25, float("-inf"))]
        return {"decoded": decoded}

    connection_created.connect(install_loader)
    try:
        with TestClient(api) as client:
            assert client.get("/types").json() == {"decoded": [False, True]}
    finally:
        connection_created.disconnect(install_loader)


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True}], indirect=True)
def test_server_side_binding_defaults_to_unnamed_statements(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/unnamed")
    async def unnamed():
        for i in range(8):
            assert await async_orm.fetch(ALIAS, "SELECT %s::int", [i]) == [(i,)]
        with pytest.raises(OperationalError, match="65535"):
            await async_orm.fetch(ALIAS, "SELECT 1 IN (" + ",".join(["%s"] * 65536) + ")", [1] * 65536)
        rows = await async_orm.fetch(
            ALIAS, "SELECT count(*) FROM pg_prepared_statements WHERE left(name, 6) = '_bolt_'", None
        )
        return {"count": rows[0][0]}

    with TestClient(api) as client:
        assert client.get("/unnamed").json() == {"count": 0}


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True, "prepare_threshold": 0}], indirect=True)
def test_cancelling_a_prepared_query_retires_the_session_after_draining(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    with TestClient(_api()) as client:
        response = client.get("/cancelled-query")

    assert response.status_code == 200, response.text
    assert response.json() == {"same_connection": False}


@pytest.mark.parametrize("on_loop", [{"server_side_binding": True}], indirect=True)
def test_bound_query_logging_uses_djangos_sync_cursor(on_loop):
    with override_settings(DEBUG=True), TestClient(_api()) as client:
        threads = client.get("/threads").json()
    assert _built_on_orm_threads(threads), threads


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_select_cache_reuses_sql_and_binds_live_values(on_loop, monkeypatch):
    api = BoltAPI()
    from django_bolt import _orm_compiler  # noqa: PLC0415

    monkeypatch.setattr(_orm_compiler, "_LIMIT", 3)
    compiles = []
    original = _orm_compiler.SQLCompiler.get_select

    def count(compiler, *args, **kwargs):
        if compiler.query.model is Tag:
            compiles.append(compiler.query.model)
        return original(compiler, *args, **kwargs)

    monkeypatch.setattr(_orm_compiler.SQLCompiler, "get_select", count)

    @api.get("/compiled")
    async def compiled():
        tags = Tag.objects.using(ALIAS)
        for name in ("rust", "django", "unused-5"):
            assert (await tags.aget(name=name)).name == name
        assert len(compiles) == 1
        with pytest.raises(Tag.DoesNotExist):
            await tags.aget(name="rust' OR TRUE --")
        assert len(compiles) == 1
        ordered = tags.order_by("name")
        assert (await ordered.afirst()).name == "django"
        assert (await ordered.alast()).name == "unused-9"
        assert len(compiles) == 3
        assert [t.name async for t in ordered[1:2]] == ["rust"]
        assert (await tags.aget(name="rust")).name == "rust"
        assert len(compiles) == 5  # Evicted the original shape.
        for names in (["rust"], ["django"], ["rust", "django"], ["rust", "rust"], []):
            rows = tags.filter(name__in=names).order_by("name").values_list("name", flat=True)
            assert [name async for name in rows] == sorted(set(names))
        assert [t async for t in tags.filter(id__in=[]).aiterator()] == []
        for order in (("name", "id"), ("id", "name")):
            row = await tags.values(*order).aget(name="rust")
            assert tuple(row) == order and row["name"] == "rust"
        # Custom SQL and parameters must always go through the regular compiler.
        for n in (12, 21):
            assert (await tags.annotate(number=RawSQL("%s", [n])).aget(name="rust")).number == n
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/compiled").json() == {"ok": True}


def test_direct_prefetch_and_chunked_prefetch_fetch_related_rows_on_loop(on_loop, monkeypatch):
    api = BoltAPI()
    reads = []
    fetchall = async_orm._Statement.fetchall

    def record(statement):
        reads.append(statement.query)
        return fetchall(statement)

    monkeypatch.setattr(async_orm._Statement, "fetchall", record)

    @api.get("/loaded")
    async def loaded():
        posts = _posts().order_by("id")
        assert [p.author.name async for p in posts.prefetch_related("author")] == ["Ada", "Ada", "Bob"]
        assert len(reads) == 2
        qs = posts.prefetch_related(models.Prefetch("tags", to_attr="loaded_tags"))
        for _ in range(2):
            assert [len(p.loaded_tags) async for p in qs] == [2, 1, 2]
        assert len(reads) == 4
        sizes = [len(p.loaded_tags) async for p in qs.aiterator(chunk_size=2)]
        assert len(reads) == 8
        return {"sizes": sizes}

    with TestClient(api) as client:
        assert client.get("/loaded").json() == {"sizes": [2, 1, 2]}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_many_parameters_reuse_only_placeholder_layout(on_loop, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    api = BoltAPI()

    @api.get("/params")
    async def many():
        sql = "SELECT " + ", ".join(["%s::text"] * 60)
        for value in ["a' --", None, "界", "a%b"]:
            assert await async_orm.fetch(ALIAS, sql, (value,) * 60) == [(value,) * 60]
        with pytest.raises(ProgrammingError):
            await async_orm.fetch(ALIAS, sql, ("missing",) * 59)
        tags = Tag.objects.using(ALIAS)
        for i in range(1, 5):
            ids = [i, *range(100, 180)]
            assert [t.pk async for t in tags.filter(id__in=ids)] == [i]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/params").json() == {"ok": True}


@pytest.fixture
def loop_selects(monkeypatch):
    queries = []
    fetchall = async_orm._Statement.fetchall

    def observe(statement):
        rows = fetchall(statement)
        queries.append((statement.link.pool.alias, statement.query))
        return rows

    monkeypatch.setattr(async_orm._Statement, "fetchall", observe)
    return queries


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_related_reads_share_paths_and_reuse_parent_objects(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/relations")
    async def relations():
        authors = Author.objects.using(ALIAS).order_by("id")
        rows = [a async for a in authors.prefetch_related("posts__tags", "posts__author", "posts__tags")]
        assert [len(a.posts.all()) for a in rows] == [2, 1, 0]
        assert all(p.author is a for a in rows for p in a.posts.all())
        assert sorted(len(p.tags.all()) for a in rows for p in a.posts.all()) == [1, 2, 2]
        assert [alias for alias, _ in loop_selects] == [ALIAS] * 3

        first = models.Prefetch("posts", queryset=_posts().order_by("id")[:1], to_attr="first_posts")
        limited = [a async for a in authors.prefetch_related(first, "first_posts__tags")]
        assert [[p.title for p in a.first_posts] for a in limited] == [["Loops"], ["Pools"], []]
        assert [len(p.tags.all()) for a in limited for p in a.first_posts] == [2, 2]
        assert len(loop_selects) == 6

        published = _posts().filter(published=True).prefetch_related("tags")
        custom = models.Prefetch("posts", queryset=published, to_attr="published_posts")
        filtered = [a async for a in authors.prefetch_related(custom, "published_posts__tags")]
        assert [len(p.tags.all()) for a in filtered for p in a.published_posts] == [2, 2]
        assert len(loop_selects) == 9
        with pytest.raises(ValueError, match="already seen with a different queryset"):
            _ = [a async for a in authors.prefetch_related("posts__tags", models.Prefetch("posts", queryset=published))]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/relations").json() == {"ok": True}


def test_one_to_one_prefetch_populates_both_caches_and_missing_values(on_loop, loop_selects):
    with connections[ALIAS].schema_editor() as editor:
        editor.create_model(User)
        editor.create_model(UserProfile)
    user = User.objects.using(ALIAS).create(username="ada", email="ada@example.org")
    User.objects.using(ALIAS).create(username="bob", email="bob@example.org")
    UserProfile.objects.using(ALIAS).create(user=user, bio="hello")
    api = BoltAPI()

    @api.get("/profiles")
    async def profiles():
        users = User.objects.using(ALIAS).order_by("id").prefetch_related("profile")
        ada, bob = [u async for u in users]
        assert ada.profile.user is ada
        with pytest.raises(UserProfile.DoesNotExist):
            _ = bob.profile
        profile = await UserProfile.objects.using(ALIAS).prefetch_related("user").aget()
        assert profile.user.profile is profile
        assert [alias for alias, _ in loop_selects] == [ALIAS] * 4
        return {"name": profile.user.username}

    with TestClient(api) as client:
        assert client.get("/profiles").json() == {"name": "ada"}


@pytest.mark.parametrize(("depth", "size"), [(1, 1), (1, 2), (4, 1)])
def test_nested_cursor_prefetch_does_not_wait_for_its_own_slot(on_loop, loop_selects, monkeypatch, depth, size):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", str(size))
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", str(depth))
    api = BoltAPI()

    @api.get("/cursor")
    async def chunks():
        qs = Author.objects.using(ALIAS).order_by("id").prefetch_related("posts__tags")
        async with asyncio.timeout(5):
            return [sorted(len(p.tags.all()) for p in a.posts.all()) async for a in qs.aiterator(chunk_size=2)]

    with TestClient(api) as client:
        assert client.get("/cursor").json() == [[1, 2], [2], []]
    assert len(loop_selects) == (2 if size == depth == 1 else 5)


def test_nested_cursor_prefetch_when_two_cursors_hold_all_slots(recorded_link, monkeypatch):
    monkeypatch.setenv("DJANGO_BOLT_LOOP_CONNECTIONS", "1")
    monkeypatch.setenv("DJANGO_BOLT_LOOP_PIPELINE_DEPTH", "2")
    api = BoltAPI()

    @api.get("/concurrent")
    async def concurrent():
        ready = asyncio.Barrier(2)

        async def collect():
            qs = Author.objects.using(ALIAS).order_by("id").prefetch_related("posts__tags")
            rows = []
            async for author in qs.aiterator():
                if not rows:
                    # Keep the first cursor open until the other has also prefetched its rows.
                    await ready.wait()
                rows.append(sorted(len(p.tags.all()) for p in author.posts.all()))
            return rows

        async with asyncio.timeout(5):
            return await asyncio.gather(collect(), collect())

    with TestClient(api) as client:
        recorded_link.traffic.clear()
        response = client.get("/concurrent")
    assert response.status_code == 200, response.text
    assert response.json() == [[[1, 2], [2], []]] * 2
    sent = b"".join(data for side, data in recorded_link.traffic if side == "client")
    assert sent.count(b"FETCH FORWARD ") == 2
    before_close = sent.partition(b'CLOSE "_bolt_curs_')[0]
    assert before_close.count(b'DECLARE "_bolt_curs_') == 2
    both_open = before_close.rpartition(b'DECLARE "_bolt_curs_')[2]
    assert both_open.count(b'FROM "django_bolt_blogpost"') == 2
    assert both_open.count(b'FROM "django_bolt_tag"') == 2


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_scalar_reads_reuse_sql_but_not_rows_or_values(on_loop, loop_selects, monkeypatch):
    from django_bolt import _orm_compiler  # noqa: PLC0415

    api = BoltAPI()
    compiles = []
    original = _orm_compiler.SQLCompiler.get_select

    def track(compiler, *args, **kwargs):
        if compiler.query.model is BlogPost:
            compiles.append(compiler.query.model)
        return original(compiler, *args, **kwargs)

    monkeypatch.setattr(_orm_compiler.SQLCompiler, "get_select", track)
    monkeypatch.setattr(_orm_compiler, "_LIMIT", 3)

    @api.get("/scalars")
    async def scalars():
        for prefix, total in (("L", 2), ("P", 1), ("%", 0), ("' OR TRUE --", 0), ("L", 2)):
            qs = _posts().filter(title__startswith=prefix)
            assert await qs.acount() == total
            assert await qs.aexists() is bool(total)
            assert qs._result_cache is None
        assert len(loop_selects) == 10
        assert len(compiles) == 2

        # A plain projection on a model with a foreign key needn't join.
        for prefix in ("L", "P"):
            qs = _posts().filter(title__startswith=prefix).order_by("title")
            assert [p.title async for p in qs] == (["Lanes", "Loops"] if prefix == "L" else ["Pools"])
        assert len(compiles) == 3
        assert await _posts().filter(title__in=["Loops", "Pools"]).acount() == 2
        assert await _posts().filter(title__startswith="L").acount() == 2
        assert len(compiles) == 5  # Scalar and row reads share the LRU limit.

        # A WHERE clause that cannot match needs no SQL.
        before = len(loop_selects)
        assert not await _posts().filter(pk__in=[]).aexists()
        assert await _posts().filter(pk__in=[]).acount() == 0
        assert len(loop_selects) == before

        assert await _posts().filter(title__startswith="L").aupdate(title="Revised") == 2
        assert await _posts().filter(title__startswith="L").acount() == 0
        assert not await _posts().filter(title__startswith="L").aexists()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/scalars").json() == {"ok": True}


def test_scalar_cache_does_not_change_complex_or_sliced_reads(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/shapes")
    async def shapes():
        for _ in range(2):
            for qs, total in (
                (_posts(), 3),
                (_posts()[1:2], 1),
                (_posts()[3:], 0),
                (_posts().values("author").distinct(), 2),
                (_posts().values("author").annotate(n=Count("id")).filter(n__gt=1), 1),
                (_posts().filter(tags__name="django"), 2),
                (_posts().filter(author__name="Cy"), 0),
                (_posts().filter(models.Q(title="Loops") | models.Q(title="Pools")), 2),
                (_posts().exclude(title="Lanes"), 2),
                (_posts().filter(title__in=_posts().filter(published=True).values("title")), 2),
                (_posts().filter(title=RawSQL("%s", ["Pools"])), 1),
            ):
                assert await qs.acount() == total
                assert await qs.aexists() is bool(total)
        assert len(loop_selects) == 44
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/shapes").json() == {"ok": True}
