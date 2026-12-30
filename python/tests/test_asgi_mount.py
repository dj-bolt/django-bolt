"""Tests for HTTP ASGI mounts."""

import asyncio
import io
import json
import threading

import msgspec
import pytest
from django.core.handlers.asgi import ASGIRequest
from django.core.management.base import CommandError
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.api import (
    _rewrite_django_mount_redirect_message,
    _rewrite_scope_for_django_mount,
)
from django_bolt.exceptions import HTTPException
from django_bolt.management.commands.runbolt import Command
from django_bolt.testing import TestClient


def test_mount_asgi_rejects_dynamic_path():
    api = BoltAPI()

    async def asgi_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    with pytest.raises(ValueError, match="static"):
        api.mount_asgi("/django/{path}", asgi_app)


def test_mount_asgi_scope_root_path_and_subpath():
    api = BoltAPI()
    captured = []

    async def asgi_app(scope, receive, send):
        event = await receive()
        captured.append(
            {
                "root_path": scope["root_path"],
                "path": scope["path"],
                "query_string": scope["query_string"],
                "event_type": event["type"],
            }
        )

        payload = json.dumps({"path": scope["path"], "root_path": scope["root_path"]}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    api.mount_asgi("/django", asgi_app)

    with TestClient(api) as client:
        root_response = client.get("/django")
        assert root_response.status_code == 200
        assert root_response.json() == {"path": "/", "root_path": "/django"}

        nested_response = client.get("/django/accounts/login/?next=%2Fadmin%2F")
        assert nested_response.status_code == 200
        assert nested_response.json() == {
            "path": "/accounts/login/",
            "root_path": "/django",
        }

    assert captured[0]["root_path"] == "/django"
    assert captured[0]["path"] == "/"
    assert captured[0]["event_type"] == "http.request"
    assert captured[1]["path"] == "/accounts/login/"
    assert captured[1]["query_string"] == b"next=%2Fadmin%2F"


def test_mount_asgi_scope_path_is_percent_decoded():
    """``path`` is percent-decoded and ``raw_path`` keeps the request bytes, so Django matches the decoded path."""
    api = BoltAPI()
    captured = []

    async def asgi_app(scope, receive, send):
        await receive()
        captured.append(scope)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/plain", asgi_app)
    api.mount_django("/django", app=asgi_app)

    with TestClient(api) as client:
        assert client.get("/plain/caf%C3%A9/a%20b").status_code == 204
        assert client.get("/django/caf%C3%A9/a%20b").status_code == 204

    plain_scope, django_scope = captured
    assert plain_scope["path"] == "/café/a b"
    assert bytes(plain_scope["raw_path"]) == b"/caf%C3%A9/a%20b"

    assert django_scope["path"] == "/django/café/a b"
    assert bytes(django_scope["raw_path"]) == b"/django/caf%C3%A9/a%20b"
    assert ASGIRequest(django_scope, io.BytesIO()).path_info == "/café/a b"


@pytest.mark.parametrize(
    ("trusted_proxies", "proxy_ssl_header", "scheme", "port", "is_secure"),
    [
        # A client that is not a declared proxy cannot choose the scheme.
        ([], None, "http", 80, False),
        # A declared proxy can. The test client connects from 127.0.0.1.
        (["127.0.0.1"], None, "https", 443, True),
        # SECURE_PROXY_SSL_HEADER is the Django opt-in. It changes Django's view only.
        ([], ("HTTP_X_FORWARDED_PROTO", "https"), "http", 80, True),
    ],
)
def test_mount_asgi_scope_scheme_follows_x_forwarded_proto_only_from_a_trusted_proxy(
    trusted_proxies, proxy_ssl_header, scheme, port, is_secure
):
    api = BoltAPI()
    captured = {}

    async def asgi_app(scope, receive, send):
        captured["scheme"] = scope["scheme"]
        captured["server"] = scope["server"]
        captured["is_secure"] = ASGIRequest(scope, io.BytesIO()).is_secure()
        await receive()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/secure", asgi_app)

    with (
        override_settings(BOLT_TRUSTED_PROXIES=trusted_proxies, SECURE_PROXY_SSL_HEADER=proxy_ssl_header),
        TestClient(api) as client,
    ):
        response = client.get(
            "/secure",
            headers={
                "Host": "example.com",
                "X-Forwarded-Proto": "https",
            },
        )

    assert response.status_code == 204
    assert captured == {"scheme": scheme, "server": ("example.com", port), "is_secure": is_secure}


@pytest.mark.parametrize(
    "forwarded_host",
    [{"X-Forwarded-Host": "evil.example"}, {"Forwarded": "host=evil.example"}],
)
def test_mount_asgi_scope_server_comes_from_the_host_header(forwarded_host):
    """A client cannot set scope["server"]. Django reads X-Forwarded-Host from the headers itself."""
    api = BoltAPI()
    captured = {}

    async def asgi_app(scope, receive, send):
        captured["server"] = scope["server"]
        await receive()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/mounted", asgi_app)

    with TestClient(api) as client:
        response = client.get("/mounted", headers={"Host": "example.com", **forwarded_host})

    assert response.status_code == 204
    assert captured["server"] == ("example.com", 80)


def test_mount_asgi_client_ignores_forwarding_headers_from_an_untrusted_peer():
    """Without BOLT_TRUSTED_PROXIES, a client cannot choose its own address."""
    api = BoltAPI()
    captured = {}

    async def asgi_app(scope, receive, send):
        captured["client"] = scope["client"]
        await receive()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/mounted", asgi_app)

    with TestClient(api) as client:
        for header, value in [
            ("X-Forwarded-For", "203.0.113.10"),
            ("X-Real-IP", "203.0.113.10"),
            ("Forwarded", "for=203.0.113.10"),
        ]:
            response = client.get("/mounted", headers={header: value})
            assert response.status_code == 204
            assert captured["client"][0] == "127.0.0.1", header


def test_mount_asgi_longest_prefix_wins():
    api = BoltAPI()

    async def short_app(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"source":"short"}', "more_body": False})

    async def long_app(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"source":"long"}', "more_body": False})

    api.mount_asgi("/d", short_app)
    api.mount_asgi("/django", long_app)

    with TestClient(api) as client:
        response = client.get("/django/admin/")
        assert response.status_code == 200
        assert response.json() == {"source": "long"}


@pytest.mark.parametrize(
    ("child_mount", "url", "root_path"),
    [("/legacy", "/v2/legacy/page", "/v2/legacy"), ("/", "/v2/page", "/v2")],
)
def test_mount_copies_the_asgi_mounts_of_the_mounted_api(child_mount, url, root_path):
    """An ASGI mount of a mounted API answers below the mount path of that API."""
    parent = BoltAPI()
    child = BoltAPI()

    async def asgi_app(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        body = json.dumps({"root_path": scope["root_path"]}).encode()
        await send({"type": "http.response.body", "body": body, "more_body": False})

    child.mount_asgi(child_mount, asgi_app)
    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get(url)
        assert response.status_code == 200
        assert response.json() == {"root_path": root_path}

    # The parent knows the copied prefix, so a second mount there is an error.
    with pytest.raises(ValueError, match="Duplicate ASGI mount prefix"):
        parent.mount_asgi(root_path, asgi_app)


def test_mount_asgi_chunked_response_body_is_combined():
    api = BoltAPI()

    async def asgi_app(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": b"hello ", "more_body": True})
        await send({"type": "http.response.body", "body": b"world", "more_body": False})

    api.mount_asgi("/stream", asgi_app)

    with TestClient(api) as client:
        response = client.get("/stream")
        assert response.status_code == 200
        assert response.text == "hello world"


def test_mount_asgi_post_body_is_buffered_single_event():
    api = BoltAPI()
    captured_body = {}

    async def asgi_app(scope, receive, send):
        event = await receive()
        captured_body["event_type"] = event["type"]
        captured_body["body"] = event.get("body", b"")
        captured_body["more_body"] = event.get("more_body")

        await send(
            {
                "type": "http.response.start",
                "status": 201,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})

    api.mount_asgi("/upload", asgi_app)

    with TestClient(api) as client:
        response = client.post("/upload", content=b"abc123")
        assert response.status_code == 201
        assert response.json() == {"ok": True}

    assert captured_body == {"event_type": "http.request", "body": b"abc123", "more_body": False}


def test_mount_asgi_enforces_max_payload_size(settings):
    settings.BOLT_MAX_UPLOAD_SIZE = 4
    api = BoltAPI()
    captured = {"called": False}

    async def asgi_app(scope, receive, send):
        captured["called"] = True
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/upload", asgi_app)

    with TestClient(api) as client:
        response = client.post("/upload", content=b"12345")

    assert response.status_code == 413
    assert captured["called"] is False


def test_mount_asgi_timeout_returns_504(settings):
    settings.BOLT_ASGI_MOUNT_TIMEOUT = 0.05
    api = BoltAPI()

    async def hanging_asgi(scope, receive, send):
        await receive()
        await asyncio.Event().wait()

    api.mount_asgi("/hang", hanging_asgi)

    with TestClient(api) as client:
        response = client.get("/hang")

    assert response.status_code == 504


def test_mount_asgi_does_not_hijack_api_trailing_slash_redirects():
    api = BoltAPI()

    @api.get("/items")
    async def items():
        return {"source": "api"}

    async def fallback_asgi(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"source":"asgi"}', "more_body": False})

    api.mount_asgi("/", fallback_asgi)

    with TestClient(api) as client:
        # TestClient follows redirects, so /items/ should resolve to API route /items.
        response = client.get("/items/")
        assert response.status_code == 200
        assert response.json() == {"source": "api"}


def test_mount_django_with_custom_app_forwards_to_mount_asgi():
    api = BoltAPI()

    async def custom_asgi(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"source":"django"}', "more_body": False})

    api.mount_django("/django", app=custom_asgi)

    with TestClient(api) as client:
        response = client.get("/django")
        assert response.status_code == 200
        assert response.json() == {"source": "django"}


def _scope_echo_app(captured: list):
    """An ASGI app that records its scope and answers 204."""

    async def app(scope, receive, send):
        await receive()
        captured.append(scope)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    return app


@pytest.mark.parametrize(
    ("mount", "url", "root_path"),
    [("/legacy", "/api/legacy/page", "/api/legacy"), ("/", "/api/page", "/api")],
)
def test_mount_asgi_applies_the_prefix_of_the_api(mount, url, root_path):
    """The prefix of the API comes before the mount path, and a second mount there is an error."""
    api = BoltAPI(prefix="/api")
    captured = []
    api.mount_asgi(mount, _scope_echo_app(captured))

    with TestClient(api) as client:
        assert client.get(url).status_code == 204

    assert captured[0]["root_path"] == root_path

    with pytest.raises(ValueError, match="Duplicate ASGI mount prefix"):
        api.mount_asgi(mount, _scope_echo_app(captured))


@pytest.mark.parametrize(("clear_root_path", "root_path"), [(False, "/django"), (True, "")])
def test_mount_django_gives_the_app_the_full_path(clear_root_path, root_path):
    """The app gets the request path with the mount prefix. ``clear_root_path`` sets ``root_path`` to ``""``."""
    api = BoltAPI()
    captured = []
    api.mount_django("/django", app=_scope_echo_app(captured), clear_root_path=clear_root_path)

    with TestClient(api) as client:
        assert client.get("/django/page").status_code == 204
        assert client.get("/django/a%20b").status_code == 204

    assert captured[0]["root_path"] == root_path
    assert captured[0]["path"] == "/django/page"
    assert bytes(captured[1]["raw_path"]) == b"/django/a%20b"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/accounts/", "/django/accounts/"),
        ("/django/accounts/", "/django/accounts/"),
        ("//other.example/accounts/", "//other.example/accounts/"),
        ("https://other.example/accounts/", "https://other.example/accounts/"),
    ],
    ids=["root-relative", "has-prefix", "scheme-relative", "absolute"],
)
def test_mount_django_redirect_location_and_other_headers(status, location, expected):
    """Only a root-relative Location gets the mount prefix. The headers before and after it stay."""
    api = BoltAPI()

    async def redirecting_app(scope, receive, send):
        await receive()
        headers = [(b"x-before", b"1"), (b"Location", location.encode()), (b"x-after", b"2")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_django("/django", app=redirecting_app)

    with TestClient(api) as client:
        response = client.get("/django/start", follow_redirects=False)

    assert response.status_code == status
    assert response.headers["location"] == expected
    assert response.headers["x-before"] == "1"
    assert response.headers["x-after"] == "2"


def test_mount_django_redirect_keeps_mount_prefix():
    api = BoltAPI()

    async def django_like_app(scope, receive, send):
        await receive()
        path = scope.get("path", "/")

        # Simulate Django APPEND_SLASH behavior.
        if not path.endswith("/"):
            location = f"{path}/"
            await send(
                {
                    "type": "http.response.start",
                    "status": 308,
                    "headers": [(b"location", location.encode("utf-8"))],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        body = json.dumps({"path": path}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    api.mount_django("/django", app=django_like_app)

    with TestClient(api) as client:
        response = client.get("/django/accounts")

    assert response.status_code == 200
    assert response.json() == {"path": "/django/accounts/"}
    assert response.history
    assert response.history[0].headers["location"] == "/django/accounts/"


def test_mount_django_rewrites_root_relative_redirect_location():
    api = BoltAPI()

    async def redirecting_app(scope, receive, send):
        await receive()
        if (scope.get("path") or "").endswith("/"):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [(b"location", b"/accounts/")],
            }
        )
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_django("/django", app=redirecting_app)

    with TestClient(api) as client:
        response = client.get("/django/accounts")

    assert response.history
    assert response.history[0].headers["location"] == "/django/accounts/"


@pytest.mark.parametrize(
    ("header_name", "header_value", "expected_value"),
    [
        (b"location", b"/accounts/", b"/django/accounts/"),
        ("location", "/accounts/", "/django/accounts/"),
    ],
    ids=["bytes", "str"],
)
def test_rewrite_django_mount_redirect_message_handles_location_value_types(header_name, header_value, expected_value):
    message = {
        "type": "http.response.start",
        "status": 302,
        "headers": [(header_name, header_value)],
    }

    rewritten = _rewrite_django_mount_redirect_message(message, "/django")

    assert rewritten["headers"][0][0] == header_name
    assert rewritten["headers"][0][1] == expected_value


def test_rewrite_scope_for_django_mount_prepends_root_path_to_subpath():
    scope = {
        "type": "http",
        "root_path": "/django",
        "path": "/accounts/login/",
        "raw_path": b"/accounts/login/",
    }

    rewritten = _rewrite_scope_for_django_mount(scope)

    assert rewritten["path"] == "/django/accounts/login/"
    assert rewritten["raw_path"] == b"/django/accounts/login/"


def test_testclient_rejects_exact_route_mount_collision():
    api = BoltAPI()

    @api.get("/django")
    async def route():
        return {"ok": True}

    async def asgi_app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    api.mount_asgi("/django", asgi_app)

    with pytest.raises(ValueError, match="exact collision"):
        TestClient(api)


def test_runbolt_rejects_exact_route_mount_collision():
    command = Command()

    routes = [("GET", "/django", 1, lambda: None)]
    asgi_mounts = [("/django", lambda _scope, _receive, _send: None)]

    with pytest.raises(CommandError, match="exact collision"):
        command.validate_asgi_mount_conflicts(routes, asgi_mounts)


def test_runbolt_allows_prefix_overlap_without_exact_collision():
    command = Command()

    routes = [("GET", "/api/items", 1, lambda: None)]
    asgi_mounts = [("/api", lambda _scope, _receive, _send: None)]

    # Exact collisions are forbidden; prefix overlap is allowed.
    command.validate_asgi_mount_conflicts(routes, asgi_mounts)


def test_runbolt_allows_a_root_mount_with_a_route_at_the_root_path():
    """A mount at "/" gets only the paths with no route, so a route at "/" does not collide with it."""
    command = Command()

    routes = [("GET", "/", 1, lambda: None)]
    asgi_mounts = [("/", lambda _scope, _receive, _send: None)]

    command.validate_asgi_mount_conflicts(routes, asgi_mounts)


def test_testclient_serves_a_route_at_the_root_path_and_a_root_mount():
    """The route answers "/", and the root mount answers each path with no route.

    A path of a route with another method gets 405, not the mount.
    """
    api = BoltAPI()

    @api.get("/")
    async def home():
        return {"home": True}

    async def asgi_app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": scope["path"].encode(), "more_body": False})

    api.mount_asgi("/", asgi_app)

    with TestClient(api, use_http_layer=True) as client:
        home_response = client.get("/")
        wrong_method = client.post("/")
        mounted = client.get("/other/path")

    assert home_response.json() == {"home": True}
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "GET, OPTIONS"
    assert mounted.status_code == 200
    assert mounted.text.endswith("/other/path")


def test_runbolt_rejects_mcp_http_route_collision():
    command = Command()
    routes = [("POST", "/mcp", 1, lambda: None)]
    mcp_mounts = [{"path": "/mcp"}]

    with pytest.raises(CommandError, match="HTTP route"):
        command.validate_mcp_mount_conflicts(routes, [], mcp_mounts)


def test_runbolt_rejects_mcp_asgi_mount_collision():
    command = Command()
    asgi_mounts = [("/mcp", lambda _scope, _receive, _send: None)]
    mcp_mounts = [{"path": "/mcp"}]

    with pytest.raises(CommandError, match="ASGI mount"):
        command.validate_mcp_mount_conflicts([], asgi_mounts, mcp_mounts)


class _CustomConfigError(Exception):
    pass


@pytest.mark.parametrize(
    ("exc_class", "exc_msg", "expected_fragments"),
    [
        (RuntimeError, "SECRET_KEY must not be empty", ["SECRET_KEY must not be empty"]),
        (_CustomConfigError, "bad config value", ["_CustomConfigError", "bad config value"]),
    ],
    ids=["builtin-exception", "custom-exception-type"],
)
def test_mount_asgi_exception_surfaces_in_response_with_debug(settings, exc_class, exc_msg, expected_fragments):
    """With DEBUG=True, the type and message of an ASGI app exception are in the HTTP 500 response."""
    settings.DEBUG = True
    api = BoltAPI()

    async def broken_asgi(scope, receive, send):
        raise exc_class(exc_msg)

    api.mount_asgi("/broken", broken_asgi)

    with TestClient(api) as client:
        response = client.get("/broken")

    assert response.status_code == 500
    for fragment in expected_fragments:
        assert fragment in response.text
    assert "Traceback (most recent call last)" in response.json()["extra"]["traceback"]


def test_mount_asgi_exception_is_not_in_the_response_without_debug(settings, capfd):
    """The exception text can hold a host, a path or a secret. It goes to the log only."""
    settings.DEBUG = False
    api = BoltAPI()

    async def broken_asgi(scope, receive, send):
        await receive()
        raise _CustomConfigError('connection to server at "10.0.0.5", port 6432 failed')

    api.mount_asgi("/broken", broken_asgi)

    with TestClient(api) as client:
        response = client.get("/broken")

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "Internal Server Error"}
    assert '_CustomConfigError: connection to server at "10.0.0.5", port 6432 failed' in capfd.readouterr().err


@pytest.mark.parametrize(
    "exc",
    [
        HTTPException(418, "teapot", headers={"X-Mount": "1"}, extra={"id": 3}),
        msgspec.ValidationError("Expected `int`, got `str`"),
    ],
    ids=["http-exception", "validation-error"],
)
def test_mount_asgi_http_and_validation_errors_are_a_500(settings, exc):
    """An ASGI app sends its own responses. Each exception from it is a 500.

    HTTPException and msgspec.ValidationError are the errors of Bolt routes.
    An ASGI app does not use them, so they get no status of their own. The
    app raises when Bolt calls it, so the error reaches the Rust core.
    """
    settings.DEBUG = False
    api = BoltAPI()

    def raising_asgi(scope, receive, send):
        raise exc

    api.mount_asgi("/raising", raising_asgi)

    with TestClient(api) as client:
        response = client.get("/raising")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert "x-mount" not in response.headers


def test_mount_asgi_logs_an_exception_of_the_call(settings, capfd):
    """The app raises before it returns a coroutine. The body has no text, so the log must have it."""
    settings.DEBUG = False
    api = BoltAPI()

    def raising_asgi(scope, receive, send):
        raise _CustomConfigError("database down")

    api.mount_asgi("/raising", raising_asgi)

    with TestClient(api) as client:
        assert client.get("/raising").status_code == 500

    assert "ASGI mount: could not start the app: _CustomConfigError: database down" in capfd.readouterr().err


def test_mount_asgi_keeps_an_exception_text_with_a_lone_surrogate(settings, capfd):
    """``os.fsdecode`` gives a lone surrogate for a byte that is not UTF-8. The rest of the text stays."""
    api = BoltAPI()

    async def broken_asgi(scope, receive, send):
        raise _CustomConfigError("no such file: bad-\udcff.txt")

    api.mount_asgi("/broken", broken_asgi)

    settings.DEBUG = True
    with TestClient(api) as client:
        response = client.get("/broken")

    assert response.status_code == 500
    assert "in broken_asgi" in response.json()["extra"]["traceback"]
    assert "_CustomConfigError: no such file: bad-" in capfd.readouterr().err


def test_mount_asgi_send_after_timeout_is_a_noop(settings):
    """Regression for #313.

    Bolt times out and cancels the app. A task can outlive the cancellation
    (Django <= 6.0 orphans ``process_request`` this way). That task must be
    able to call ``send`` without ``http.response.start sent more than once``.
    """
    settings.BOLT_ASGI_MOUNT_TIMEOUT = 0.5
    api = BoltAPI()
    outcome: dict[str, object] = {}
    done = threading.Event()

    async def late_sender(send, cancelled):
        try:
            await cancelled.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"late", "more_body": False})
            outcome["ok"] = True
        except BaseException as exc:  # noqa: BLE001 - record what the orphan saw
            outcome["error"] = repr(exc)
        finally:
            done.set()

    async def orphaning_asgi(scope, receive, send):
        # Release the orphan only after Bolt cancels the app on timeout.
        cancelled = asyncio.Event()
        try:
            await asyncio.shield(late_sender(send, cancelled))
        finally:
            cancelled.set()

    api.mount_asgi("/slow", orphaning_asgi)

    with TestClient(api) as client:
        response = client.get("/slow")
        assert response.status_code == 504
        assert done.wait(timeout=2)

    assert outcome == {"ok": True}


def test_mount_asgi_duplicate_response_start_still_raises():
    api = BoltAPI()
    outcome: dict[str, object] = {}

    async def double_start(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        except RuntimeError as exc:
            outcome["error"] = str(exc)
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    api.mount_asgi("/double", double_start)

    with TestClient(api) as client:
        assert client.get("/double").status_code == 200

    assert outcome == {"error": "http.response.start sent more than once"}


@pytest.mark.parametrize("status", [0, 99, 1000, 65536])
def test_mount_asgi_status_that_is_not_an_http_status_is_a_500(settings, status):
    settings.DEBUG = True
    api = BoltAPI()

    async def bad_status(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    api.mount_asgi("/bad-status", bad_status)

    with TestClient(api) as client:
        response = client.get("/bad-status")
    assert response.status_code == 500
    assert f"The status in http.response.start must be an int from 100 to 999, got {status}" in response.text


def test_mount_asgi_head_request_does_not_fake_a_disconnect():
    api = BoltAPI()
    seen: list[str] = []
    done = threading.Event()

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            message = await asyncio.wait_for(receive(), timeout=0.2)
            seen.append(message["type"])
        except TimeoutError:
            seen.append("no-disconnect")
        done.set()
        await send({"type": "http.response.body", "body": b"body", "more_body": False})

    api.mount_asgi("/h", app)

    with TestClient(api) as client:
        response = client.head("/h")
        assert response.status_code == 200
        assert done.wait(timeout=2)

    assert seen == ["no-disconnect"]


def test_mount_asgi_body_before_start_raises_in_the_app():
    # ASGI: http.response.start comes first. Bolt buffered an early body chunk and sent it after the start.
    api = BoltAPI()
    errors = []

    async def asgi_app(scope, receive, send):
        await receive()
        try:
            await send({"type": "http.response.body", "body": b"early", "more_body": True})
        except RuntimeError as exc:
            errors.append(str(exc))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    api.mount_asgi("/app", asgi_app)

    with TestClient(api) as client:
        response = client.get("/app/x")

    assert (response.status_code, response.text) == (200, "ok")
    assert errors == ["http.response.body sent before http.response.start"]


@pytest.mark.parametrize("exc_class", [SystemExit, KeyboardInterrupt])
def test_mount_asgi_serves_requests_after_an_app_raises_an_exit_exception(settings, exc_class):
    """All mounts share one event loop. An app that calls sys.exit() must not stop it for the other requests."""
    settings.DEBUG = False
    settings.BOLT_ASGI_MOUNT_TIMEOUT = 2
    api = BoltAPI()

    async def exits(scope, receive, send):
        raise exc_class("secret-value")

    async def works(scope, receive, send):
        await asyncio.sleep(0)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    api.mount_asgi("/exits", exits)
    api.mount_asgi("/works", works)

    with TestClient(api) as client:
        exit_responses = [client.get("/exits") for _ in range(2)]
        response = client.get("/works")

    for exit_response in exit_responses:
        assert exit_response.status_code == 500
        assert exit_response.json() == {"detail": "Internal Server Error"}
    assert response.status_code == 200
    assert response.text == "ok"


def test_eager_mount_exit_returns_500_and_keeps_loop_running(settings):
    settings.DEBUG = False
    settings.BOLT_ASGI_MOUNT_TIMEOUT = 1
    api = BoltAPI()
    previous_factory = None

    async def app(scope, receive, send):
        nonlocal previous_factory
        loop = asyncio.get_running_loop()
        if scope["path"].endswith("/enable"):
            previous_factory = loop.get_task_factory()
            loop.set_task_factory(asyncio.eager_task_factory)
        elif scope["path"].endswith("/exit"):
            raise SystemExit("simulated exit")
        else:
            loop.set_task_factory(previous_factory)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    api.mount_asgi("/test", app)
    with TestClient(api) as client:
        try:
            assert client.get("/test/enable").status_code == 200
            response = client.get("/test/exit")
        finally:
            restored = client.get("/test/restore")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert restored.status_code == 200
