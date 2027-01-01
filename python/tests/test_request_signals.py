"""``BOLT_EMIT_SIGNALS``: Django's request signals around each request."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Annotated, Any

import pytest
from django.core.signals import request_finished, request_started
from django.db import close_old_connections
from django.test import override_settings

from django_bolt import BoltAPI, Request
from django_bolt.api import _start_before_django_61
from django_bolt.exceptions import HTTPException
from django_bolt.params import Header
from django_bolt.testing import TestClient


@pytest.fixture
def events():
    """The request signals that Django sends, in order, with the handler calls between them."""
    events: list[tuple] = []

    def on_started(sender, scope, **kwargs):
        events.append(("started", sender, scope["type"], scope["method"], scope["path"]))

    def on_finished(sender, **kwargs):
        events.append(("finished", sender))

    request_started.connect(on_started)
    request_finished.connect(on_finished)
    yield events
    request_started.disconnect(on_started)
    request_finished.disconnect(on_finished)


def _api(events: list[tuple]) -> BoltAPI:
    api = BoltAPI()

    @api.post("/items")
    async def create_item():
        events.append(("handler",))
        return {"ok": True}

    @api.get("/missing")
    async def missing():
        raise HTTPException(404, "No item")

    return api


@pytest.mark.django_db
def test_request_signals_wrap_each_request_when_enabled(settings, events):
    # Django's own receivers of these signals read the state of the database connections.
    settings.BOLT_EMIT_SIGNALS = True

    with TestClient(_api(events)) as client:
        assert client.post("/items").json() == {"ok": True}
        assert events == [("started", BoltAPI, "http", "POST", "/items"), ("handler",), ("finished", BoltAPI)]

        # request_finished also follows a handler that raises.
        del events[:]
        assert client.get("/missing").status_code == 404
        assert events == [("started", BoltAPI, "http", "GET", "/missing"), ("finished", BoltAPI)]


def test_no_request_signal_by_default(events):
    with TestClient(_api(events)) as client:
        assert client.post("/items").status_code == 200

    assert events == [("handler",)]


@pytest.fixture
def started_scopes():
    """The scope of each ``request_started`` signal, in the order of the requests."""
    scopes: list[dict[str, Any]] = []

    def receiver(sender: Any, scope: dict[str, Any] | None = None, **kwargs: Any) -> None:
        scopes.append(scope)

    # Django connects close_old_connections to both signals. It checks each
    # open database connection, which a test without the database must not do.
    # The test client of Django disconnects it for the same reason.
    request_started.disconnect(close_old_connections)
    request_finished.disconnect(close_old_connections)
    request_started.connect(receiver)
    try:
        yield scopes
    finally:
        request_started.disconnect(receiver)
        request_started.connect(close_old_connections)
        request_finished.connect(close_old_connections)


def _plain(api: BoltAPI) -> None:
    @api.get("/route")
    async def handler():
        return {"ok": True}


def _sync(api: BoltAPI) -> None:
    @api.get("/route")
    def handler():
        return {"ok": True}


def _reads_one_header(api: BoltAPI) -> None:
    @api.get("/route")
    async def handler(x_other: Annotated[str, Header()] = ""):
        return {"ok": True}


@pytest.mark.parametrize("register", [_plain, _sync, _reads_one_header])
def test_request_started_gets_the_query_string_and_the_headers(started_scopes, register: Callable) -> None:
    """The scope has them also when the route reads no query and no header."""
    with override_settings(BOLT_EMIT_SIGNALS=True):
        api = BoltAPI()
    register(api)

    with TestClient(api) as client:
        assert client.get("/route?a=1&b=x%20y", headers={"X-Test": "one"}).status_code == 200
        assert client.get("/route").status_code == 200

    first, second = started_scopes
    assert first["type"] == "http"
    assert first["method"] == "GET"
    assert first["path"] == "/route"
    assert first["query_string"] == b"a=1&b=x%20y"
    assert first["headers"]["x-test"] == "one"
    assert second["query_string"] == b""
    assert "x-test" not in second["headers"]


def _awaiting(api: BoltAPI) -> None:
    @api.get("/route")
    async def handler():
        await asyncio.sleep(0)
        return {"ok": True}


@pytest.mark.parametrize("register", [_awaiting, _plain, _sync, _reads_one_header])
def test_mounted_routes_use_the_parent_signal_scope(started_scopes, register):
    with override_settings(BOLT_EMIT_SIGNALS=False):
        child = BoltAPI()
        register(child)
    with override_settings(BOLT_EMIT_SIGNALS=True):
        parent = BoltAPI()
        parent.mount("/sub", child)
    with TestClient(parent) as client:
        assert client.get("/sub/route?a=1", headers={"X-Test": "one"}).status_code == 200
    (scope,) = started_scopes
    assert scope["path"] == "/sub/route"
    assert scope["query_string"] == b"a=1"
    assert scope["headers"]["x-test"] == "one"


@pytest.mark.django_db
def test_request_finished_runs_when_a_start_receiver_fails(events, settings):
    settings.BOLT_EMIT_SIGNALS = True

    def fail(sender, **kwargs):
        raise RuntimeError("start failed")

    request_started.connect(fail, sender=BoltAPI)
    try:
        with TestClient(_api(events), raise_server_exceptions=False) as client:
            assert client.post("/items").status_code == 500
        assert events == [("started", BoltAPI, "http", "POST", "/items"), ("finished", BoltAPI)]
    finally:
        request_started.disconnect(fail, sender=BoltAPI)


@pytest.mark.django_db
def test_start_failure_survives_a_finish_failure(settings, events):
    settings.BOLT_EMIT_SIGNALS = True

    def fail_start(sender, **kwargs):
        raise ValueError("start failed")

    def fail_finish(sender, **kwargs):
        raise RuntimeError("finish failed")

    request_started.connect(fail_start, sender=BoltAPI)
    request_finished.connect(fail_finish, sender=BoltAPI)
    try:
        with TestClient(_api(events)) as client, pytest.raises(ValueError, match="start failed") as error:
            client.post("/items")
        assert isinstance(error.value.__cause__, RuntimeError)
        assert str(error.value.__cause__) == "finish failed"
        assert events == [("started", BoltAPI, "http", "POST", "/items"), ("finished", BoltAPI)]
    finally:
        request_finished.disconnect(fail_finish, sender=BoltAPI)
        request_started.disconnect(fail_start, sender=BoltAPI)


def test_legacy_start_propagates_receiver_cancellation(started_scopes):
    async def cancel(sender, **kwargs):
        raise asyncio.CancelledError("cancel start")

    request_started.connect(cancel, sender=BoltAPI)
    try:
        with pytest.raises(asyncio.CancelledError, match="cancel start"):
            asyncio.run(_start_before_django_61(sender=BoltAPI, scope={}))
    finally:
        request_started.disconnect(cancel, sender=BoltAPI)


@pytest.mark.django_db
def test_start_waits_for_a_receiver_that_returns_a_task(settings):
    settings.BOLT_EMIT_SIGNALS = True
    calls = []

    async def record():
        await asyncio.sleep(0)
        calls.append("start")

    @inspect.markcoroutinefunction
    def start(sender, **kwargs):
        return asyncio.create_task(record())

    request_started.connect(start, sender=BoltAPI)
    try:
        with TestClient(_api(calls)) as client:
            assert client.post("/items").status_code == 200
        assert calls == ["start", ("handler",)]
    finally:
        request_started.disconnect(start, sender=BoltAPI)


@pytest.mark.django_db
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_start_keeps_the_original_exception_cause(settings, caplog, cleanup_fails):
    settings.BOLT_EMIT_SIGNALS = True

    async def fail(sender, **kwargs):
        raise ValueError("start failed") from KeyError("missing")

    def finish(sender, **kwargs):
        if cleanup_fails:
            raise RuntimeError("cleanup failed")

    request_started.connect(fail, sender=BoltAPI)
    request_finished.connect(finish, sender=BoltAPI)
    try:
        with TestClient(_api([])) as client, pytest.raises(ValueError, match="start failed") as error:
            client.post("/items")
        assert isinstance(error.value.__cause__, KeyError)
        if cleanup_fails:
            assert "RuntimeError: cleanup failed" in caplog.text
    finally:
        request_finished.disconnect(finish, sender=BoltAPI)
        request_started.disconnect(fail, sender=BoltAPI)


@pytest.mark.django_db
def test_finish_waits_for_other_start_receivers(settings):
    settings.BOLT_EMIT_SIGNALS = True
    events = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_start(sender, **kwargs):
        started.set()
        try:
            await asyncio.wait_for(release.wait(), timeout=2)
        finally:
            events.append("settled")

    async def fail_start(sender, **kwargs):
        await started.wait()
        raise ValueError("start failed")

    async def finish(sender, **kwargs):
        events.append("finish")
        release.set()

    request_started.connect(slow_start, sender=BoltAPI)
    request_started.connect(fail_start, sender=BoltAPI)
    request_finished.connect(finish, sender=BoltAPI)
    try:
        with TestClient(_api(events), raise_server_exceptions=False) as client:
            assert client.post("/items").status_code == 500
        assert events == ["settled", "finish"]
    finally:
        request_finished.disconnect(finish, sender=BoltAPI)
        request_started.disconnect(fail_start, sender=BoltAPI)
        request_started.disconnect(slow_start, sender=BoltAPI)


def test_a_signal_receiver_cannot_change_handler_headers(started_scopes):
    with override_settings(BOLT_EMIT_SIGNALS=True):
        api = BoltAPI()

    @api.get("/headers")
    async def headers(request: Request):
        return {"value": request.headers["x-test"]}

    def redact(sender, scope, **kwargs):
        scope["headers"]["x-test"] = "redacted"

    request_started.connect(redact, sender=BoltAPI)
    try:
        with TestClient(api) as client:
            result = client.get("/headers", headers={"X-Test": "original"})
        assert started_scopes[0]["headers"]["x-test"] == "redacted"
        assert result.json() == {"value": "original"}
    finally:
        request_started.disconnect(redact, sender=BoltAPI)


def test_signal_headers_keep_strings_when_the_handler_takes_an_int(started_scopes):
    with override_settings(BOLT_EMIT_SIGNALS=True):
        api = BoltAPI()

    @api.get("/count")
    async def count(x_count: Annotated[int, Header()]):
        return {"count": x_count}

    with TestClient(api) as client:
        response = client.get("/count", headers={"X-Count": "007", "X-Other": "test"})
        assert response.json() == {"count": 7}
    (scope,) = started_scopes
    assert scope["headers"]["x-count"] == "007"
    assert scope["headers"]["x-other"] == "test"


def test_signal_query_bytes_keep_the_original_encoding(started_scopes):
    with override_settings(BOLT_EMIT_SIGNALS=True):
        api = BoltAPI()

    @api.get("/raw")
    async def raw(request: Request):
        return request._signal_query_string.decode("ascii")

    query = "q=one+two&q=%3F?&empty=&v=%E2%82%AC"
    with TestClient(api) as client:
        assert client.get(f"/raw?{query}").text == query
    assert started_scopes[0]["query_string"] == query.encode("ascii")


def test_no_signal_without_the_setting(started_scopes) -> None:
    finished: list[Any] = []

    def receiver(sender: Any, **kwargs: Any) -> None:
        finished.append(sender)

    request_finished.connect(receiver)
    try:
        api = BoltAPI()
        _plain(api)
        with TestClient(api) as client:
            assert client.get("/route?a=1").status_code == 200
    finally:
        request_finished.disconnect(receiver)

    assert started_scopes == []
    assert finished == []
