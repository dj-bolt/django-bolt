"""
Tests for JWT authentication and Django User integration.

Tests JWT token creation, validation, and Django User model integration
with type-safe dependency injection.

Uses pytest-django for proper Django configuration.
"""

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from django.conf import settings  # noqa: PLC0415
from django.contrib.auth import get_user_model
from django.db import InterfaceError, OperationalError
from django.test import override_settings

from django_bolt import APIView, BoltAPI, Router, ViewSet, WebSocket, action
from django_bolt.auth import (
    AllowAny,
    IsAuthenticated,
    JWTAuthentication,
    create_jwt_for_user,
    extract_user_id_from_context,
    get_auth_context,
    get_current_user,
)
from django_bolt.auth.backends import revocation_takes_claims
from django_bolt.openapi import OpenAPIConfig
from django_bolt.openapi.schema_generator import SchemaGenerator
from django_bolt.params import Depends
from django_bolt.testing import TestClient, WebSocketTestClient

# Mark all tests to use Django DB
pytestmark = pytest.mark.django_db


def test_create_jwt_for_user():
    """Test creating JWT tokens for Django users."""
    User = get_user_model()

    # Create a test user
    user = User.objects.create(username="testuser", email="test@example.com", is_staff=True, is_superuser=False)

    # Create JWT token
    token = create_jwt_for_user(user, secret="my-secret")

    # Decode and verify
    decoded = jwt.decode(token, "my-secret", algorithms=["HS256"])

    assert decoded["sub"] == str(user.id)
    assert decoded["username"] == "testuser"
    assert decoded["email"] == "test@example.com"
    assert decoded["is_staff"] is True
    assert decoded["is_superuser"] is False
    assert "exp" in decoded
    assert "iat" in decoded

    # Clean up
    user.delete()
    print("✓ JWT token creation for user works correctly")


def _plain_user(**fields):
    """A user object that sets only the given fields, to check which claims the token gets."""
    base = {"id": 7, "is_staff": False, "is_superuser": True, "username": "plain"}
    return SimpleNamespace(**{**base, **fields})


def test_create_jwt_for_user_adds_the_name_claims():
    user = _plain_user(email="plain@example.com", first_name="Ada", last_name="Lovelace")

    decoded = jwt.decode(create_jwt_for_user(user, secret="my-secret"), "my-secret", algorithms=["HS256"])

    assert decoded["first_name"] == "Ada"
    assert decoded["last_name"] == "Lovelace"
    assert decoded["email"] == "plain@example.com"


@pytest.mark.parametrize(
    "fields",
    [{}, {"email": "", "first_name": "", "last_name": ""}],
    ids=["no-attributes", "empty-values"],
)
def test_create_jwt_for_user_leaves_out_missing_optional_claims(fields):
    decoded = jwt.decode(
        create_jwt_for_user(_plain_user(**fields), secret="my-secret"), "my-secret", algorithms=["HS256"]
    )

    assert not {"email", "first_name", "last_name"} & decoded.keys()


def test_create_jwt_for_user_expires_in_one_hour_by_default():
    decoded = jwt.decode(create_jwt_for_user(_plain_user(), secret="my-secret"), "my-secret", algorithms=["HS256"])

    assert decoded["exp"] - decoded["iat"] == 3600
    assert decoded["sub"] == "7"


def test_create_jwt_for_user_signs_with_the_given_algorithm():
    token = create_jwt_for_user(_plain_user(), secret="my-secret", algorithm="HS512", expires_in=60)

    assert jwt.get_unverified_header(token)["alg"] == "HS512"
    decoded = jwt.decode(token, "my-secret", algorithms=["HS512"])
    assert decoded["exp"] - decoded["iat"] == 60


def test_create_jwt_with_extra_claims():
    """Test creating JWT tokens with custom claims."""
    User = get_user_model()

    user = User.objects.create(username="admin", email="admin@example.com", is_staff=True, is_superuser=True)

    # Create token with extra claims
    token = create_jwt_for_user(
        user,
        secret="secret",
        extra_claims={"permissions": ["users.create", "users.delete"], "role": "admin", "department": "engineering"},
    )

    # Decode and verify
    decoded = jwt.decode(token, "secret", algorithms=["HS256"])

    assert decoded["sub"] == str(user.id)
    assert decoded["permissions"] == ["users.create", "users.delete"]
    assert decoded["role"] == "admin"
    assert decoded["department"] == "engineering"

    # Clean up
    user.delete()
    print("✓ JWT with extra claims works correctly")


@pytest.mark.parametrize("name", ["sub", "exp", "iat", "is_staff", "is_superuser"])
def test_create_jwt_refuses_an_extra_claim_that_replaces_a_standard_claim(name):
    """An extra claim cannot replace the identity, the lifetime or the privilege flags."""
    with pytest.raises(ValueError, match="^extra_claims must not contain") as raised:
        create_jwt_for_user(_plain_user(), secret="secret", extra_claims={name: 1, "jti": "token-1"})

    assert str(raised.value) == (
        f"extra_claims must not contain the standard claims ['{name}']. "
        "create_jwt_for_user() sets them from the user and from expires_in."
    )


def test_jwt_authentication_with_django_user():
    """Test JWT authentication extracts correct user data."""
    User = get_user_model()

    # Create test user
    user = User.objects.create(username="jwtuser", email="jwt@example.com", is_staff=False, is_superuser=False)

    # Create API with JWT auth
    api = BoltAPI()

    @api.get("/protected", auth=[JWTAuthentication(secret="test-secret")], guards=[IsAuthenticated()])
    async def protected_endpoint(request: dict):
        context = request["context"]
        return {
            "user_id": context.get("user_id"),
            "is_staff": context.get("is_staff"),
            "is_superuser": context.get("is_superuser"),
            "auth_backend": context.get("auth_backend"),
        }

    # Verify route registered
    assert len(api._routes) == 1

    # Clean up
    user.delete()
    print("✓ JWT authentication with Django User works")


def test_django_user_dependency_injection():
    """Test type-safe Django User dependency injection with Depends()."""
    # Create API with the dependency (using imported get_current_user)
    api = BoltAPI()

    @api.get("/me", auth=[JWTAuthentication(secret="test-secret")], guards=[IsAuthenticated()])
    async def get_current_user_endpoint(user=Depends(get_current_user)):
        """
        Endpoint that receives Django User instance via dependency injection.

        The 'user' parameter is the actual Django User model instance,
        not just a dictionary. You have full access to:
        - user.id, user.username, user.email
        - user.is_staff, user.is_superuser, user.is_active
        - user.first_name, user.last_name, user.date_joined
        - All custom fields if using a custom User model
        - All User model methods
        """
        if user is None:
            return {"error": "User not found"}

        return {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
        }

    # Verify the route was registered correctly
    assert len(api._routes) == 1
    method, path, handler_id, handler_fn = api._routes[0]
    assert method == "GET"
    assert path == "/me"

    # Verify handler metadata
    assert handler_id in api._handler_meta
    meta = api._handler_meta[handler_id]
    assert "fields" in meta

    # Check that the dependency parameter was detected
    fields = meta["fields"]
    user_field = next((f for f in fields if f.name == "user"), None)
    assert user_field is not None
    assert user_field.source == "dependency"
    assert user_field.dependency is not None

    print("✓ Django User dependency injection metadata correct")


def test_jwt_utils_extract_user_id():
    """Test extracting user_id from request context."""
    # Mock request with context
    request = {"context": {"user_id": "123", "is_staff": True, "auth_backend": "jwt"}}

    user_id = extract_user_id_from_context(request)
    assert user_id == "123"

    # Test with missing context
    empty_request = {}
    user_id = extract_user_id_from_context(empty_request)
    assert user_id is None

    print("✓ extract_user_id_from_context works correctly")


def test_jwt_utils_get_auth_context():
    """Test getting full auth context."""
    request = {
        "context": {
            "user_id": "456",
            "is_staff": False,
            "is_superuser": True,
            "auth_backend": "jwt",
            "permissions": ["read", "write"],
        }
    }

    ctx = get_auth_context(request)
    assert ctx["user_id"] == "456"
    assert ctx["is_staff"] is False
    assert ctx["is_superuser"] is True
    assert ctx["auth_backend"] == "jwt"
    assert ctx["permissions"] == ["read", "write"]

    print("✓ get_auth_context works correctly")


def test_jwt_utils_get_auth_context_without_context_is_an_empty_dict():
    """A request with no authentication context gives an empty dict that the caller can read."""
    ctx = get_auth_context({})

    assert ctx == {}
    assert ctx.get("user_id") is None


async def _handler_with_jti(jti):
    return False


async def _handler_with_jti_and_claims(jti, claims):
    return False


@pytest.mark.parametrize(
    ("handler", "takes_claims"),
    [
        (_handler_with_jti, False),
        (_handler_with_jti_and_claims, True),
        # Bolt cannot read the signature of these. It passes the jti only.
        (int, False),
        (42, False),
    ],
    ids=["jti-only", "jti-and-claims", "no-signature", "not-callable"],
)
def test_revocation_handler_gets_the_claims_only_when_it_takes_two_arguments(handler, takes_claims):
    assert revocation_takes_claims(handler) is takes_claims


def test_jwt_claims_stored_in_context():
    """Test that JWT claims are properly stored in request context."""
    User = get_user_model()

    user = User.objects.create(username="claimsuser", email="claims@example.com", is_staff=True, is_superuser=False)

    # Create token with custom claims
    token = create_jwt_for_user(
        user,
        secret="secret",
        extra_claims={
            "permissions": ["read", "write"],
            "tenant_id": "tenant123",
        },
    )

    # Decode to verify claims are there
    decoded = jwt.decode(token, "secret", algorithms=["HS256"])
    assert decoded["permissions"] == ["read", "write"]
    assert decoded["tenant_id"] == "tenant123"

    # Clean up
    user.delete()
    print("✓ JWT claims storage verified")


def test_jwt_expiration():
    """Test JWT expiration handling."""
    User = get_user_model()

    user = User.objects.create(username="expuser")

    # Create an expired token
    expired_payload = {
        "sub": str(user.id),
        "exp": int(time.time()) - 100,  # Expired 100 seconds ago
        "iat": int(time.time()) - 200,
    }
    expired_token = jwt.encode(expired_payload, "secret", algorithm="HS256")

    # Verify it's expired
    try:
        jwt.decode(expired_token, "secret", algorithms=["HS256"])
        raise AssertionError("Should have raised ExpiredSignatureError")
    except jwt.ExpiredSignatureError:
        pass  # Expected

    # Create a valid token
    valid_token = create_jwt_for_user(user, secret="secret")
    decoded = jwt.decode(valid_token, "secret", algorithms=["HS256"])
    assert decoded["sub"] == str(user.id)

    # Clean up
    user.delete()
    print("✓ JWT expiration handling works")


def test_jwt_uses_django_secret_key():
    """Test that JWTAuthentication uses Django SECRET_KEY by default."""
    # Create JWT auth without explicit secret
    auth = JWTAuthentication()

    # Should use Django's SECRET_KEY
    assert auth.secret == settings.SECRET_KEY
    print("✓ JWT uses Django SECRET_KEY by default")


def test_a_guarded_route_with_no_auth_backend_uses_jwt():
    """A guard that needs a user, with no ``auth`` and no setting: the route gets ``JWTAuthentication()``."""
    api = BoltAPI()

    @api.get("/guarded", guards=[IsAuthenticated()])
    async def guarded(request):
        return {"user_id": request.context["user_id"]}

    @api.get("/open")
    async def open_route():
        return {"ok": True}

    # Rust stops at AllowAny, so no guard of this route needs a user.
    @api.get("/allow-any", guards=[AllowAny(), IsAuthenticated()])
    async def allow_any():
        return {"ok": True}

    # An explicit empty list keeps its meaning: no backend.
    @api.get("/no-backend", auth=[], guards=[IsAuthenticated()])
    async def no_backend():
        return {"ok": True}

    with override_settings(BOLT_AUTHENTICATION_CLASSES=[]):

        @api.get("/no-default-backend", guards=[IsAuthenticated()])
        async def no_default_backend():
            return {"ok": True}

    user = _plain_user()
    bearer = {"authorization": f"Bearer {create_jwt_for_user(user)}"}
    other_key = {"authorization": f"Bearer {create_jwt_for_user(user, secret='not-the-secret-key-of-the-project')}"}
    with TestClient(api) as client:
        valid = client.get("/guarded", headers=bearer)
        assert (valid.status_code, valid.json()) == (200, {"user_id": "7"})
        assert client.get("/guarded").status_code == 401
        assert client.get("/guarded", headers=other_key).status_code == 401
        assert client.get("/open").status_code == 200
        assert client.get("/allow-any").status_code == 200
        assert client.get("/no-backend", headers=bearer).status_code == 401
        assert client.get("/no-default-backend", headers=bearer).status_code == 401

    # Each reader sees the same backends: the OpenAPI document shows them.
    paths = SchemaGenerator(api, OpenAPIConfig(title="Test", version="1")).generate().to_schema()["paths"]
    assert paths["/guarded"]["get"]["security"] == [{"BearerAuth": []}]
    for path in ("/open", "/allow-any", "/no-backend", "/no-default-backend"):
        assert "security" not in paths[path]["get"], path


@pytest.mark.asyncio
async def test_the_jwt_default_applies_for_each_source_of_the_guards():
    """The guards of a router, a class, an action, the settings and a WebSocket route give the same default."""
    api = BoltAPI()
    router = Router(prefix="/router", guards=[IsAuthenticated()])

    @router.get("/items")
    async def router_items():
        return {"ok": True}

    api.include_router(router)

    @api.view("/view")
    class GuardedView(APIView):
        guards = [IsAuthenticated()]

        async def get(self, request):
            return {"ok": True}

    @api.viewset("/viewset")
    class GuardedViewSet(ViewSet):
        guards = [IsAuthenticated]

        async def list(self, request):
            return []

        @action(methods=["GET"], detail=False)
        async def extra(self, request):
            return {"ok": True}

        @action(methods=["GET"], detail=False, guards=[AllowAny()])
        async def public(self, request):
            return {"ok": True}

    with override_settings(BOLT_DEFAULT_PERMISSION_CLASSES=[IsAuthenticated()]):

        @api.get("/default-guards")
        async def default_guards():
            return {"ok": True}

    @api.websocket("/ws", guards=[IsAuthenticated()])
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("connected")

    bearer = {"authorization": f"Bearer {create_jwt_for_user(_plain_user())}"}
    with TestClient(api) as client:
        for path in ("/router/items", "/view", "/viewset", "/viewset/extra", "/default-guards"):
            assert client.get(path).status_code == 401, path
            assert client.get(path, headers=bearer).status_code == 200, path
        assert client.get("/viewset/public").status_code == 200

    async with WebSocketTestClient(api, "/ws", headers=bearer) as websocket:
        assert await websocket.receive_text() == "connected"
    with pytest.raises(PermissionError, match="Authentication required"):
        async with WebSocketTestClient(api, "/ws"):
            pass


def test_jwt_custom_secret_overrides():
    """Test that explicit secret overrides Django SECRET_KEY."""
    # Create with explicit secret
    auth = JWTAuthentication(secret="custom-secret")

    # Should use the explicit secret, not Django's
    assert auth.secret == "custom-secret"
    assert auth.secret != settings.SECRET_KEY
    print("✓ Explicit JWT secret overrides Django SECRET_KEY")


@pytest.mark.asyncio
async def test_get_user_reraises_operational_error():
    """Test that OperationalError propagates instead of being swallowed.

    Regression test for https://github.com/dj-bolt/django-bolt/issues/165
    OperationalError must propagate so Django's connection pool can detect
    dead connections and recover.
    """
    auth = JWTAuthentication(secret="test-secret")

    with (
        patch(
            "django_bolt.auth.backends.load_user_by_pk_sync",
            side_effect=OperationalError("connection reset"),
        ),
        pytest.raises(OperationalError),
    ):
        await auth.get_user("1", {})


@pytest.mark.asyncio
async def test_get_user_reraises_interface_error():
    """Test that InterfaceError propagates instead of being swallowed.

    Regression test for https://github.com/dj-bolt/django-bolt/issues/165
    """
    auth = JWTAuthentication(secret="test-secret")

    with (
        patch(
            "django_bolt.auth.backends.load_user_by_pk_sync",
            side_effect=InterfaceError("connection closed"),
        ),
        pytest.raises(InterfaceError),
    ):
        await auth.get_user("1", {})


def test_get_user_sync_reraises_operational_error():
    """Test that sync get_user reraises OperationalError.

    Regression test for https://github.com/dj-bolt/django-bolt/issues/165
    """
    auth = JWTAuthentication(secret="test-secret")

    with (
        patch(
            "django_bolt.auth.backends.load_user_by_pk_sync",
            side_effect=OperationalError("connection reset"),
        ),
        pytest.raises(OperationalError),
    ):
        auth.get_user_sync("1")


def test_get_user_sync_reraises_interface_error():
    """Test that sync get_user reraises InterfaceError.

    Regression test for https://github.com/dj-bolt/django-bolt/issues/165
    """
    auth = JWTAuthentication(secret="test-secret")

    with (
        patch(
            "django_bolt.auth.backends.load_user_by_pk_sync",
            side_effect=InterfaceError("connection closed"),
        ),
        pytest.raises(InterfaceError),
    ):
        auth.get_user_sync("1")


def test_get_user_sync_reports_a_load_error_on_stderr_and_gives_no_user(capsys):
    """An error that is not a lost connection gives no user. The reason goes to stderr."""
    auth = JWTAuthentication(secret="test-secret")

    with patch("django_bolt.auth.backends.load_user_by_pk_sync", side_effect=RuntimeError("boom")):
        assert auth.get_user_sync("42") is None

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error loading user 42 in JWTAuthentication: RuntimeError: boom\n"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])


def test_create_jwt_preserves_datetime_not_before():
    nbf = datetime(2020, 1, 1, 3, tzinfo=timezone(timedelta(hours=3)))
    encoded = create_jwt_for_user(_plain_user(), secret="secret", extra_claims={"nbf": nbf})
    assert jwt.decode(encoded, "secret", algorithms=["HS256"])["nbf"] == int(nbf.timestamp())
