"""
`@rate_limit(key="user")` and `key="api_key"` count per authenticated identity.

The check runs after authentication. A caller without an identity falls back
to one bucket per client address. Tokens are minted with the public
`create_jwt_for_user()` API. Refs #301.
"""

from __future__ import annotations

import time

import jwt
import pytest
from django.contrib.auth import get_user_model

from django_bolt import BoltAPI, Router, WebSocket
from django_bolt.auth import (
    APIKeyAuthentication,
    IsAuthenticated,
    JWTAuthentication,
    SessionAuthentication,
    create_jwt_for_user,
)
from django_bolt.middleware import rate_limit
from django_bolt.testing import TestClient, WebSocketTestClient

SECRET = "rate-limit-identity-secret"
BURST = 3
AUTHENTICATED_BURST = 6

# Each HTTP test client starts with empty buckets, so the tests do not share
# them. One token a second keeps the refill out of a test: BURST + 1 requests
# must take a second before a refilled token turns the 429 into a 200.
RPS = 1


def bearer(user) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_jwt_for_user(user, secret=SECRET)}"}


def _make_api(key: str, auth, guards=(), authenticated=None):
    api = BoltAPI()

    @api.get("/limited", auth=auth, guards=list(guards))
    @rate_limit(rps=RPS, burst=BURST, key=key, authenticated=authenticated)
    async def limited():
        return {"ok": True}

    return api


def _statuses(client, n: int, **kwargs) -> list[int]:
    return [client.get("/limited", **kwargs).status_code for _ in range(n)]


@pytest.fixture
def users(db):
    model = get_user_model()
    return [model.objects.create(username=f"u{i}") for i in range(3)]


@pytest.mark.django_db
def test_user_key_gives_each_user_its_own_bucket(users):
    with TestClient(_make_api("user", [JWTAuthentication(secret=SECRET)])) as client:
        # Each bucket gets its burst and the 429 in a row, so a refill cannot
        # come between them.
        for user in users:
            assert _statuses(client, BURST + 1, headers=bearer(user)) == [200] * BURST + [429]


@pytest.mark.django_db
def test_user_key_still_limits_one_user(users):
    with TestClient(_make_api("user", [JWTAuthentication(secret=SECRET)])) as client:
        assert _statuses(client, BURST + 2, headers=bearer(users[0])) == [200] * BURST + [429, 429]


@pytest.mark.django_db
def test_user_key_unauthenticated_callers_share_an_ip_bucket(users):
    """No identity: limit per client address, and do not touch any user's bucket."""
    with TestClient(_make_api("user", [JWTAuthentication(secret=SECRET)])) as client:
        assert _statuses(client, BURST + 1) == [200] * BURST + [429]
        assert _statuses(client, BURST, headers=bearer(users[0])) == [200] * BURST


@pytest.mark.django_db
def test_guard_rejects_before_counting_on_the_shared_bucket(users):
    """A rejected request spends nothing from the bucket it would have used.

    The route keys on `api_key` but authenticates with JWT, so a valid caller
    has no API-key identity and lands in the same no-identity bucket as the
    rejected callers. A 401 that still counted would show up here.
    """
    api = _make_api("api_key", [JWTAuthentication(secret=SECRET)], guards=[IsAuthenticated()])
    with TestClient(api) as client:
        assert _statuses(client, BURST + 2) == [401] * (BURST + 2)
        assert _statuses(client, BURST, headers=bearer(users[0])) == [200] * BURST
        # The bucket is spent now, which proves the caller really was counted
        # in it — so the earlier 401s shared it and left it untouched.
        assert _statuses(client, 1, headers=bearer(users[1])) == [429]


def test_api_key_gives_each_key_its_own_bucket():
    auth = [APIKeyAuthentication(api_keys={"key-a", "key-b"}, header="x-api-key")]
    with TestClient(_make_api("api_key", auth)) as client:
        for key in ("key-a", "key-b"):
            assert _statuses(client, BURST + 1, headers={"X-API-Key": key}) == [200] * BURST + [429]


def test_api_key_unknown_key_falls_back_to_ip_bucket():
    """An invalid key has no identity; it cannot pick a fresh bucket per value."""
    auth = [APIKeyAuthentication(api_keys={"key-a"}, header="x-api-key")]
    with TestClient(_make_api("api_key", auth)) as client:
        statuses = [client.get("/limited", headers={"X-API-Key": f"bogus-{i}"}).status_code for i in range(BURST + 1)]
        assert statuses == [200] * BURST + [429]


@pytest.mark.django_db
def test_api_key_ignores_jwt_identity(users):
    """`key="api_key"` counts API keys only. A JWT caller is limited by address."""
    auth = [JWTAuthentication(secret=SECRET), APIKeyAuthentication(api_keys={"key-a"}, header="x-api-key")]
    with TestClient(_make_api("api_key", auth)) as client:
        statuses = [client.get("/limited", headers=bearer(u)).status_code for u in users] + [
            client.get("/limited", headers=bearer(users[0])).status_code
        ]
        assert statuses == [200] * BURST + [429]
        assert _statuses(client, BURST, headers={"X-API-Key": "key-a"}) == [200] * BURST


@pytest.mark.parametrize("key", ["user", "api_key"])
def test_identity_key_without_auth_fails_at_startup(key):
    """No backend can ever produce an identity, so the route must not start."""
    with pytest.raises(ValueError, match=f'key="{key}"'):
        TestClient(_make_api(key, None))


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_websocket_guard_rejects_before_counting_on_the_shared_bucket(users):
    """The WebSocket backend counts the bucket only after guards pass.

    Same shape as the HTTP test: `api_key` key with JWT authentication, so
    the rejected and the accepted caller share the no-identity bucket. A
    rejected upgrade that still counted would exhaust it and turn a later
    rejection into "Rate limit exceeded".
    """
    api = BoltAPI()

    @api.websocket("/ws/limited", auth=[JWTAuthentication(secret=SECRET)], guards=[IsAuthenticated()])
    @rate_limit(rps=RPS, burst=BURST, key="api_key")
    async def limited(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("connected")

    async def connect(headers=None):
        async with WebSocketTestClient(
            api, "/ws/limited", headers=headers, cors_allowed_origins=["*"], read_django_settings=False
        ) as websocket:
            return await websocket.receive_text()

    for _ in range(BURST + 2):
        with pytest.raises(PermissionError) as excinfo:
            await connect()
        assert "Authentication required" in str(excinfo.value)

    for _ in range(BURST):
        assert await connect(bearer(users[0])) == "connected"

    with pytest.raises(PermissionError) as excinfo:
        await connect(bearer(users[1]))
    assert "Rate limit exceeded" in str(excinfo.value)


@pytest.mark.django_db
@pytest.mark.asyncio
async def test_websocket_uses_the_authenticated_limit(users):
    api = BoltAPI()

    @api.websocket("/ws/limited", auth=[JWTAuthentication(secret=SECRET)])
    @rate_limit(rps=RPS, burst=BURST, key="user", authenticated={"rps": RPS, "burst": AUTHENTICATED_BURST})
    async def limited(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("connected")

    async def connect(headers=None):
        async with WebSocketTestClient(
            api, "/ws/limited", headers=headers, cors_allowed_origins=["*"], read_django_settings=False
        ) as websocket:
            return await websocket.receive_text()

    for _ in range(AUTHENTICATED_BURST):
        assert await connect(bearer(users[0])) == "connected"
    with pytest.raises(PermissionError) as excinfo:
        await connect(bearer(users[0]))
    assert "Rate limit exceeded" in str(excinfo.value)

    for _ in range(BURST):
        assert await connect() == "connected"
    with pytest.raises(PermissionError) as excinfo:
        await connect()
    assert "Rate limit exceeded" in str(excinfo.value)


@pytest.mark.django_db
def test_authenticated_limit_applies_to_a_caller_with_an_identity(users):
    """A signed-in caller gets the higher authenticated limit, and nobody else does."""
    api = _make_api(
        "user",
        [JWTAuthentication(secret=SECRET)],
        authenticated={"rps": RPS, "burst": AUTHENTICATED_BURST},
    )
    with TestClient(api) as client:
        # Each class has its own buckets, so the two runs do not refill each other.
        assert _statuses(client, AUTHENTICATED_BURST + 1, headers=bearer(users[0])) == [200] * AUTHENTICATED_BURST + [
            429
        ]
        assert _statuses(client, BURST + 1) == [200] * BURST + [429]


def test_authenticated_limit_applies_to_an_api_key():
    auth = [APIKeyAuthentication(api_keys={"key-a"}, header="x-api-key")]
    api = _make_api("api_key", auth, authenticated={"rps": RPS, "burst": AUTHENTICATED_BURST})
    with TestClient(api) as client:
        assert _statuses(client, AUTHENTICATED_BURST + 1, headers={"X-API-Key": "key-a"}) == [
            200
        ] * AUTHENTICATED_BURST + [429]
        # An unknown key has no identity and counts per client address.
        statuses = [client.get("/limited", headers={"X-API-Key": f"bogus-{i}"}).status_code for i in range(BURST + 1)]
        assert statuses == [200] * BURST + [429]


def test_the_dict_form_applies_the_authenticated_limit(users):
    router = Router(
        middleware=[
            {
                "type": "rate_limit",
                "rps": RPS,
                "burst": BURST,
                "key": "user",
                "authenticated": {"rps": RPS, "burst": AUTHENTICATED_BURST},
            }
        ]
    )

    @router.get("/limited", auth=[JWTAuthentication(secret=SECRET)])
    async def limited():
        return {"ok": True}

    api = BoltAPI()
    api.include_router(router)

    with TestClient(api) as client:
        assert _statuses(client, AUTHENTICATED_BURST + 1, headers=bearer(users[0])) == [200] * AUTHENTICATED_BURST + [
            429
        ]
        assert _statuses(client, BURST + 1) == [200] * BURST + [429]


def _token(payload: dict, secret: str = SECRET) -> dict[str, str]:
    return {"Authorization": "Bearer " + jwt.encode(payload, secret, algorithm="HS256")}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(
            lambda: _token({"sub": "1", "exp": int(time.time()) + 600}, "wrong-secret"),
            id="forged",
        ),
        pytest.param(lambda: _token({"sub": "1", "exp": int(time.time()) - 600}), id="expired"),
        pytest.param(lambda: _token({"exp": int(time.time()) + 600}), id="no-sub"),
    ],
)
def test_only_a_verified_token_with_sub_gets_the_authenticated_limit(users, headers):
    api = _make_api(
        "user",
        [JWTAuthentication(secret=SECRET)],
        authenticated={"rps": RPS, "burst": AUTHENTICATED_BURST},
    )
    with TestClient(api) as client:
        assert _statuses(client, BURST + 1, headers=headers()) == [200] * BURST + [429]


@pytest.mark.django_db
def test_a_429_gives_the_limit_that_applied(users):
    """The headers name the authenticated limit, not the base limit of the route."""
    api = BoltAPI()

    @api.get("/limited", auth=[JWTAuthentication(secret=SECRET)])
    @rate_limit(rps=1000, burst=1000, key="user", authenticated={"rps": 1, "burst": 1})
    async def limited():
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/limited", headers=bearer(users[0])).status_code == 200
        rejected = client.get("/limited", headers=bearer(users[0]))
        assert rejected.status_code == 429
        assert rejected.headers["x-ratelimit-limit"] == "1"
        assert rejected.headers["x-ratelimit-burst"] == "1"


@pytest.mark.parametrize(
    ("kwargs", "error", "match"),
    [
        ({"key": "ip", "authenticated": {"rps": 2}}, ValueError, 'key="user" or key="api_key"'),
        ({"key": "user", "authenticated": {}}, ValueError, '"rps" or "burst"'),
        ({"key": "user", "authenticated": {"limit": 2}}, ValueError, 'only "rps" and "burst"'),
        ({"key": "user", "authenticated": {"rps": 0}}, ValueError, "authenticated rps must be 1 or more"),
        (
            {"key": "user", "authenticated": {"rps": 2**32}},
            ValueError,
            "rate_limit authenticated rps must be at most 4294967295, got 4294967296",
        ),
        (
            {"key": "user", "authenticated": {"burst": 2**32}},
            ValueError,
            "rate_limit authenticated burst must be at most 4294967295, got 4294967296",
        ),
        ({"key": "user", "authenticated": 5}, TypeError, "must be a dict"),
        ({"key": "user", "authenticated": {1: 2}}, TypeError, "keys must be str"),
    ],
)
def test_a_bad_authenticated_limit_raises(kwargs, error, match):
    with pytest.raises(error, match=match):
        rate_limit(rps=1, **kwargs)


@pytest.mark.parametrize(
    ("key", "auth", "needed"),
    [
        ("user", [SessionAuthentication()], "a JWT or API key auth backend"),
        ("api_key", [JWTAuthentication(secret=SECRET)], "an API key auth backend"),
        ("api_key", [SessionAuthentication()], "an API key auth backend"),
    ],
)
def test_authenticated_without_a_backend_that_gives_its_identity_fails_at_startup(key, auth, needed):
    with pytest.raises(ValueError, match=needed):
        TestClient(_make_api(key, auth, authenticated={"rps": 1, "burst": AUTHENTICATED_BURST}))


@pytest.mark.django_db
def test_authenticated_with_a_session_and_jwt_backend_starts_and_limits_the_jwt(users):
    api = _make_api(
        "user",
        [SessionAuthentication(), JWTAuthentication(secret=SECRET)],
        authenticated={"rps": RPS, "burst": AUTHENTICATED_BURST},
    )
    with TestClient(api) as client:
        assert _statuses(client, AUTHENTICATED_BURST + 1, headers=bearer(users[0])) == [200] * AUTHENTICATED_BURST + [
            429
        ]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {"type": "rate_limit", "rps": 1, "burst": None, "key": None},
            [200, 200, 429],
        ),
        (
            {"type": "rate_limit", "rps": None, "burst": 1, "key": None},
            [200],
        ),
    ],
    ids=["burst-and-key", "rps-and-key"],
)
def test_a_none_top_level_dict_value_is_a_missing_value(config, expected):
    """Python checks the dict with None dropped, and Rust reads it the same way."""
    api = BoltAPI(middleware=[config])

    @api.get("/limited")
    async def limited():
        return {"ok": True}

    with TestClient(api) as client:
        # A missing burst is 2x rps, and a missing key is "ip". The rps=None
        # case gets the default 100 rps, so its bucket refills in 10 ms. It
        # checks startup and the first response only; the Rust parser test
        # checks the exact default counts.
        assert _statuses(client, len(expected)) == expected


def test_a_default_burst_stays_in_a_u32():
    """Rust keeps each count in a u32, so a doubled rps saturates."""

    async def base_route():
        return {}

    async def authenticated_route():
        return {}

    config = rate_limit(rps=2**31)(base_route).__bolt_middleware__[0]
    assert config["burst"] == 2**32 - 1
    config = rate_limit(rps=1, key="user", authenticated={"rps": 2**31})(authenticated_route).__bolt_middleware__[0]
    assert config["authenticated"] == {"rps": 2**31, "burst": 2**32 - 1}


def test_a_none_authenticated_value_is_a_missing_value():
    """A None value of the nested dict is a missing value, in Python and in Rust."""

    async def route():
        return {}

    config = rate_limit(rps=7, key="user", authenticated={"rps": None, "burst": 5})(route).__bolt_middleware__[0]
    assert config["authenticated"] == {"rps": 7, "burst": 5}
    with pytest.raises(ValueError, match='"rps" or "burst"'):
        rate_limit(key="user", authenticated={"burst": None})
