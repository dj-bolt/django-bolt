from __future__ import annotations

import itertools
import sys
import time
import types
import uuid
from typing import ClassVar

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.exceptions import ImproperlyConfigured
from django.urls import path
from django.utils.module_loading import import_string

from django_bolt import BoltAPI, OpenAPIConfig
from django_bolt.auth import (
    DjangoCacheRevocation,
    DjangoORMRevocation,
    InMemoryRevocation,
    IsAuthenticated,
    JWTAuthentication,
    JWTAuthViews,
)
from django_bolt.auth.revocation_db.models import RevokedToken
from django_bolt.auth.tokens import create_token_pair, rotate_refresh_token
from django_bolt.testing import TestClient

pytestmark = pytest.mark.django_db


class User:
    pk = "view-user"
    is_active = True


def test_ready_made_cookie_lifecycle_routes():
    api = BoltAPI()
    store = InMemoryRevocation()

    async def validate(request, credentials):
        if credentials.username == "alice" and credentials.password == "correct":
            return User()
        return None

    JWTAuthViews(
        store=store,
        secret="a-secure-test-secret-that-is-long-enough",
        secure_cookies=False,
        credential_validator=validate,
    ).register(api)

    with TestClient(api) as client:
        denied = client.post("/auth/login", json={"username": "alice", "password": "wrong"})
        assert denied.status_code == 401

        login = client.post("/auth/login", json={"username": "alice", "password": "correct"})
        assert login.status_code == 200
        assert client.cookies.get("access_token")
        assert client.cookies.get("refresh_token")

        headers = {"Sec-Fetch-Site": "none"}
        refreshed = client.post("/auth/refresh", headers=headers)
        assert refreshed.status_code == 200

        logout_all = client.post("/auth/logout-all", headers=headers)
        assert logout_all.status_code == 200
        assert client.cookies.get("access_token") is None
        assert client.cookies.get("refresh_token") is None


def test_failed_login_has_the_challenge_of_the_token_routes():
    """RFC 9110 15.5.2: a 401 has a WWW-Authenticate header. The login route has no auth backend."""
    api = BoltAPI()

    async def nobody(request, credentials):
        return None

    JWTAuthViews(
        store=InMemoryRevocation(),
        secret="a-secure-test-secret-that-is-long-enough",
        credential_validator=nobody,
    ).register(api)

    with TestClient(api) as client:
        denied = client.post("/auth/login", json={"username": "alice", "password": "wrong"})
        no_token = client.post("/auth/refresh", headers={"Sec-Fetch-Site": "none"})

    assert denied.status_code == 401
    assert denied.json() == {"detail": "Invalid credentials"}
    assert no_token.status_code == 401
    # The tokens of the views are in cookies, so the scheme is the scheme of a cookie backend.
    assert denied.headers["www-authenticate"] == no_token.headers["www-authenticate"] == "ApiKey"


def test_auth_views_are_documented_in_openapi():
    api = BoltAPI()
    JWTAuthViews(store=InMemoryRevocation(), secret="a-secure-test-secret-that-is-long-enough").register(api)
    api._register_openapi_routes()

    with TestClient(api) as client:
        schema = client.get("/docs/openapi.json").json()
    assert set(schema["paths"]) >= {
        "/auth/login",
        "/auth/refresh",
        "/auth/logout",
        "/auth/logout-all",
    }


SECRET = "a-secure-test-secret-that-is-long-enough"


def _views_api(api: BoltAPI | None = None, **options) -> BoltAPI:
    api = api or BoltAPI()

    async def validate(request, credentials):
        return User() if credentials.password == "correct" else None

    options.setdefault("secret", SECRET)
    JWTAuthViews(store=InMemoryRevocation(), credential_validator=validate, **options).register(api)
    return api


LOGIN = {"username": "alice", "password": "correct"}
NO_CSRF_ORIGIN = {"Sec-Fetch-Site": "none"}


def _refresh_cookies(response) -> dict[str, list[str]]:
    """Give the attributes of each refresh_token cookie of the response, by the cookie path."""
    cookies = {}
    for cookie in response.headers.get_list("set-cookie"):
        if cookie.startswith("refresh_token="):
            attributes = cookie.split("; ")
            cookies[next(a.removeprefix("Path=") for a in attributes if a.startswith("Path="))] = attributes
    return cookies


def _sets(response, path: str) -> bool:
    """Tell if the response sets a refresh cookie with this path."""
    return "Max-Age=0" not in _refresh_cookies(response).get(path, ["Max-Age=0"])


def _expires(response, path: str) -> bool:
    """Tell if the response expires the refresh cookie with this path."""
    return "Max-Age=0" in _refresh_cookies(response).get(path, [])


@pytest.mark.parametrize("secure_cookies", [True, False], ids=["secure", "not-secure"])
def test_cookies_are_secure_unless_the_project_turns_it_off(secure_cookies):
    options = {} if secure_cookies else {"secure_cookies": False}

    with TestClient(_views_api(**options)) as client:
        login = client.post("/auth/login", json=LOGIN)

    cookies = login.headers.get_list("set-cookie")
    assert len(cookies) == 2
    for cookie in cookies:
        attributes = cookie.split("; ")
        assert ("Secure" in attributes) is secure_cookies
        assert "HttpOnly" in attributes


@pytest.mark.parametrize(
    ("prefix", "path"),
    [("/", "/"), ("", "/"), ("/auth", "/auth"), ("/api/auth/", "/api/auth")],
)
def test_refresh_cookie_path_is_the_prefix_of_the_routes(prefix, path):
    """The refresh cookie has the path of the routes. Routes at the root give the path ``/``."""
    api = _views_api(prefix=prefix, secure_cookies=False)

    with TestClient(api) as client:
        login = client.post(f"{path.rstrip('/')}/login", json=LOGIN)
        assert login.status_code == 200
        assert _sets(login, path)

        logout = client.post(f"{path.rstrip('/')}/logout", headers=NO_CSRF_ORIGIN)
        assert logout.status_code == 200, logout.text
        # The cookie that clears the refresh cookie has the same path, or the browser keeps the cookie.
        assert _expires(logout, path)


_urlconf_names = itertools.count()


@pytest.fixture
def mount_urlconf(settings):
    """Return a function that makes ``urlpatterns`` the ROOT_URLCONF, in a new module each time."""
    created: list[str] = []

    def make(urlpatterns: list) -> None:
        name = f"tests._jwt_auth_views_urls_{next(_urlconf_names)}"
        module = types.ModuleType(name)
        module.urlpatterns = urlpatterns
        sys.modules[name] = module
        created.append(name)
        settings.ROOT_URLCONF = name

    yield make
    for name in created:
        sys.modules.pop(name, None)


@pytest.mark.parametrize("serving", ["api-prefix", "mounted", "urlconf", "urlconf-parameter", "script-name"])
def test_refresh_cookie_path_is_the_served_path_of_the_routes(serving, mount_urlconf, settings):
    """A browser sends the refresh cookie to the refresh route also when the routes are served under a prefix.

    The cookie jar of the client sends a cookie only to the paths under its ``Path``, as a browser does.
    """
    request_prefix, cookie_path = {
        "api-prefix": ("/api/v1", "/api/v1/auth"),
        "mounted": ("/v2", "/v2/auth"),
        "urlconf": ("/accounts", "/accounts/auth"),
        "urlconf-parameter": ("/acme", "/acme/auth"),
        "script-name": ("/accounts", "/sub/accounts/auth"),
    }[serving]
    if serving == "api-prefix":
        api = _views_api(BoltAPI(prefix="/api/v1"), secure_cookies=False)
    elif serving == "mounted":
        api = BoltAPI()
        api.mount("/v2", _views_api(secure_cookies=False))
    else:
        # The docs of an API cannot be under a prefix with a path parameter.
        api = _views_api(
            BoltAPI(openapi_config=OpenAPIConfig(title="API", version="1", enabled=False)), secure_cookies=False
        )
        if serving == "script-name":
            settings.FORCE_SCRIPT_NAME = "/sub"
        django_prefix = "<str:tenant>/" if serving == "urlconf-parameter" else "accounts/"
        mount_urlconf([path(django_prefix, api.urls)])

    def send_like_the_browser(response) -> None:
        # The browser sends the cookie to /sub/accounts/auth/refresh, and the proxy removes /sub.
        # The client of the test is behind the proxy, so it cannot match the path itself.
        if serving == "script-name":
            token = response.cookies["refresh_token"]
            client.cookies.clear()
            client.cookies.set("refresh_token", token)

    with TestClient(api) as client:
        login = client.post(f"{request_prefix}/auth/login", json=LOGIN)
        assert login.status_code == 200, login.text
        assert _sets(login, cookie_path)
        send_like_the_browser(login)

        refreshed = client.post(f"{request_prefix}/auth/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text
        assert _sets(refreshed, cookie_path)
        send_like_the_browser(refreshed)

        logout = client.post(f"{request_prefix}/auth/logout", headers=NO_CSRF_ORIGIN)
        assert logout.status_code == 200, logout.text
        # The cookie that clears the refresh cookie has the same path, or the browser keeps the cookie.
        assert _expires(logout, cookie_path)


def test_refresh_cookie_path_is_percent_encoded():
    """A browser compares the cookie path with the encoded path of the request."""
    api = _views_api(prefix="/café auth", secure_cookies=False)

    with TestClient(api) as client:
        login = client.post("/caf%C3%A9%20auth/login", json=LOGIN)
        assert login.status_code == 200, login.text
        assert _sets(login, "/caf%C3%A9%20auth")
        # The path of an earlier version is the same path, so no cookie expires.
        assert list(_refresh_cookies(login)) == ["/caf%C3%A9%20auth"]

        refreshed = client.post("/caf%C3%A9%20auth/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text


@pytest.mark.parametrize(
    ("tenant", "cookie_path"),
    [
        # A browser sends these characters of a path as they are, so the cookie path keeps them.
        ("acme|eu[1]^x", "/acme|eu[1]^x/auth"),
        # A cookie path cannot hold ";", and the browser compares the path as it sent it.
        # The nearest parent path with no ";" covers the routes, and nothing can add an attribute.
        ("a;Domain=evil.example", "/"),
    ],
    ids=["raw-characters", "semicolon"],
)
def test_refresh_cookie_path_keeps_the_characters_that_the_client_sent(tenant, cookie_path, mount_urlconf):
    api = _views_api(
        BoltAPI(openapi_config=OpenAPIConfig(title="API", version="1", enabled=False)), secure_cookies=False
    )
    mount_urlconf([path("<str:tenant>/", api.urls)])

    with TestClient(api) as client:
        login = client.post(f"/{tenant}/auth/login", json=LOGIN)
        assert login.status_code == 200, login.text
        assert _sets(login, cookie_path)
        assert not any("Domain" in cookie for cookie in login.headers.get_list("set-cookie"))

        refreshed = client.post(f"/{tenant}/auth/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text


@pytest.mark.parametrize(("views_prefix", "legacy_path"), [("", "/"), ("/auth", "/auth")])
def test_new_cookie_path_expires_the_refresh_cookie_of_an_earlier_version(views_prefix, legacy_path):
    """An earlier version set the refresh cookie at the prefix of JWTAuthViews only.

    A browser keeps that cookie next to the new one, and then sends two refresh cookies.
    Bolt refuses a request with two cookies of one name, so the old cookie must expire.
    """
    api = _views_api(BoltAPI(prefix="/api"), prefix=views_prefix, secure_cookies=False)
    routes = f"/api{views_prefix}"

    with TestClient(api) as client:
        client.cookies.set("refresh_token", "from-an-earlier-version", domain="testserver.local", path=legacy_path)
        login = client.post(f"{routes}/login", json=LOGIN)
        assert login.status_code == 200, login.text
        assert _expires(login, legacy_path)
        assert _sets(login, routes)

        refreshed = client.post(f"{routes}/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text

        logout = client.post(f"{routes}/logout", headers=NO_CSRF_ORIGIN)
        assert logout.status_code == 200, logout.text
        assert client.cookies.get("refresh_token") is None


def test_cookie_path_of_an_earlier_version_is_not_expired_when_it_is_the_same():
    """Routes with no prefix keep the cookie path of earlier versions, so nothing expires."""
    with TestClient(_views_api(secure_cookies=False)) as client:
        login = client.post("/auth/login", json=LOGIN)

    assert list(_refresh_cookies(login)) == ["/auth"]
    assert _sets(login, "/auth")


def test_views_use_the_given_key_algorithm_and_prefix():
    """Login signs with the secret, algorithm and ``kid`` of the views. The refresh route accepts these tokens."""
    api = _views_api(algorithm="HS512", kid="key-1", prefix="/api/auth-X/", secure_cookies=False)

    with TestClient(api) as client:
        login = client.post("/api/auth-X/login", json=LOGIN)
        assert login.status_code == 200
        access = client.cookies.get("access_token")
        refresh = client.cookies.get("refresh_token")
        for token in (access, refresh):
            assert jwt.get_unverified_header(token)["kid"] == "key-1"
            assert jwt.decode(token, SECRET, algorithms=["HS512"])["sub"] == "view-user"
        # Only the new prefix has routes.
        assert client.post("/auth/login", json=LOGIN).status_code == 404

        refreshed = client.post("/api/auth-X/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text
        assert client.cookies.get("refresh_token") != refresh
        assert client.post("/api/auth-X/logout", headers=NO_CSRF_ORIGIN).status_code == 200


@pytest.fixture(scope="module")
def rsa_pems() -> tuple[str, str]:
    """Give one RSA key pair as (private PEM, public PEM). Key generation is slow."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private_pem, public_pem


def test_views_sign_with_the_private_key_and_verify_with_the_public_key(rsa_pems):
    """With an asymmetric algorithm, ``secret`` signs the tokens and ``public_key`` verifies them."""
    private_pem, public_pem = rsa_pems
    api = _views_api(secret=private_pem, public_key=public_pem, algorithm="RS256", kid="k1", secure_cookies=False)

    @api.get("/me", auth=[JWTAuthentication(public_key=public_pem, algorithms=["RS256"])], guards=[IsAuthenticated()])
    async def me(request):
        return {"user_id": request["context"]["user_id"]}

    with TestClient(api) as client:
        assert client.post("/auth/login", json=LOGIN).status_code == 200
        first_refresh = client.cookies.get("refresh_token")

        refreshed = client.post("/auth/refresh", headers=NO_CSRF_ORIGIN)
        assert refreshed.status_code == 200, refreshed.text
        access = client.cookies.get("access_token")
        refresh = client.cookies.get("refresh_token")
        assert refresh != first_refresh
        # The refresh route signs the new pair with the private key.
        for token in (access, refresh):
            assert jwt.get_unverified_header(token)["kid"] == "k1"
            assert jwt.decode(token, public_pem, algorithms=["RS256"])["sub"] == "view-user"

        # A route of the application verifies the access token with the public key only.
        profile = client.get("/me", headers={"Authorization": f"Bearer {access}"})
        assert profile.status_code == 200, profile.text
        assert profile.json() == {"user_id": "view-user"}

        assert client.post("/auth/logout", headers=NO_CSRF_ORIGIN).status_code == 200
        assert client.cookies.get("refresh_token") is None


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"algorithm": "RS256", "secret": "private-pem"}, "requires 'secret' and 'public_key'"),
        ({"algorithm": "RS256", "public_key": "public-pem"}, "requires 'secret' and 'public_key'"),
        ({"public_key": "public-pem"}, "'public_key' only with an asymmetric algorithm"),
    ],
    ids=["asymmetric-without-public-key", "asymmetric-without-private-key", "hmac-with-public-key"],
)
def test_keys_that_do_not_match_the_algorithm_fail_at_construction(options, message):
    """A key set that cannot work must stop the startup, not the first refresh."""
    with pytest.raises(ImproperlyConfigured, match=message):
        JWTAuthViews(store=InMemoryRevocation(), **options)


def test_refresh_cookie_without_a_jti_is_rejected():
    """A refresh token that cannot be revoked must not reach the lifecycle routes."""
    now = int(time.time())
    claims = {"sub": "view-user", "typ": "refresh", "fam": "family-1", "ver": 0, "iat": now, "exp": now + 600}
    token = jwt.encode(claims, SECRET, algorithm="HS256")

    with TestClient(_views_api()) as client:
        for path in ("/auth/refresh", "/auth/logout", "/auth/logout-all"):
            response = client.post(path, headers={"Cookie": f"refresh_token={token}", **NO_CSRF_ORIGIN})
            assert response.status_code == 401, path

        # The same token with a jti passes the check.
        claims["jti"] = "jti-1"
        token = jwt.encode(claims, SECRET, algorithm="HS256")
        response = client.post("/auth/logout-all", headers={"Cookie": f"refresh_token={token}", **NO_CSRF_ORIGIN})
        assert response.status_code == 200, response.text


def _post_with_refresh(client: TestClient, path: str, token: str):
    """Send one refresh token, and no other cookie, to a lifecycle route."""
    client.cookies.clear()
    return client.post(path, headers={"Cookie": f"refresh_token={token}", **NO_CSRF_ORIGIN})


@pytest.mark.parametrize("path", ["/auth/logout", "/auth/logout-all"])
def test_used_refresh_token_cannot_log_out_the_token_that_replaced_it(path):
    """Refresh uses R0 and gives R1. R0 must not end the session of R1."""
    with TestClient(_views_api(secure_cookies=False)) as client:
        client.post("/auth/login", json=LOGIN)
        used = client.cookies.get("refresh_token")
        assert client.post("/auth/refresh", headers=NO_CSRF_ORIGIN).status_code == 200
        live = client.cookies.get("refresh_token")

        rejected = _post_with_refresh(client, path, used)
        assert rejected.status_code == 401
        # The body is the same as for a token that the refresh route rejects.
        assert rejected.json() == {"detail": "Invalid token"}
        assert _post_with_refresh(client, "/auth/refresh", live).status_code == 200


def test_refresh_token_from_before_logout_all_cannot_log_out_a_new_login():
    """Logout-all makes R0 invalid. R0 must not log out the next login, R1."""
    with TestClient(_views_api(secure_cookies=False)) as client:
        client.post("/auth/login", json=LOGIN)
        old = client.cookies.get("refresh_token")
        assert client.post("/auth/logout-all", headers=NO_CSRF_ORIGIN).status_code == 200
        client.post("/auth/login", json=LOGIN)
        new = client.cookies.get("refresh_token")

        assert _post_with_refresh(client, "/auth/logout-all", old).status_code == 401
        assert _post_with_refresh(client, "/auth/refresh", new).status_code == 200
        # The tokens of the new login have version 1. They are live, so they can log out.
        assert client.post("/auth/logout", headers=NO_CSRF_ORIGIN).status_code == 200


class _RefreshDuringLogout(DjangoCacheRevocation):
    """A store where a second process rotates the token while logout runs.

    The rotation runs after logout reads the state of the token and before logout revokes the family.
    """

    def __init__(self) -> None:
        super().__init__(key_prefix=f"refresh-during-logout:{uuid.uuid4()}:")
        self.claims_to_rotate = None
        self.rotated = None

    async def get_user_version(self, user_id: str) -> int:
        version = await super().get_user_version(user_id)
        if self.claims_to_rotate is not None:
            claims, self.claims_to_rotate = self.claims_to_rotate, None
            self.rotated = await rotate_refresh_token(claims, store=self, secret=SECRET)
        return version


def test_logout_ends_the_token_that_a_refresh_at_the_same_moment_gave():
    """Logout of R0 and refresh of R0 run at the same moment. R1 lives longer than R0.

    R1 must stay dead after the server stops accepting R0.
    """
    api = BoltAPI()
    store = _RefreshDuringLogout()

    async def validate(request, credentials):
        return User()

    JWTAuthViews(store=store, secret=SECRET, secure_cookies=False, credential_validator=validate).register(api)

    with TestClient(api) as client:
        # R0 is 57 seconds after its ``exp``. The server accepts it for 3 more seconds.
        old = create_token_pair("logout-race-user", secret=SECRET, refresh_ttl=-57)
        store.claims_to_rotate = old.refresh_claims
        assert _post_with_refresh(client, "/auth/logout", old.refresh_token).status_code == 200
        replacement = store.rotated.refresh_token
        assert _post_with_refresh(client, "/auth/refresh", replacement).status_code == 401

        # An entry of the cache store lives until ``exp`` of its token plus 60 seconds, in full seconds.
        time.sleep(max(0.0, old.refresh_claims["exp"] + 61.2 - time.time()))
        assert _post_with_refresh(client, "/auth/refresh", replacement).status_code == 401


def test_logged_out_refresh_token_cannot_log_out_everywhere():
    """Logout revokes the family of R0. R0 must not log out the other session, R1."""
    with TestClient(_views_api(secure_cookies=False)) as client:
        client.post("/auth/login", json=LOGIN)
        logged_out = client.cookies.get("refresh_token")
        client.post("/auth/login", json=LOGIN)
        other = client.cookies.get("refresh_token")
        assert _post_with_refresh(client, "/auth/logout", logged_out).status_code == 200

        assert _post_with_refresh(client, "/auth/logout-all", logged_out).status_code == 401
        assert _post_with_refresh(client, "/auth/refresh", other).status_code == 200


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["inactive", "deleted"])
def test_default_refresh_refuses_a_user_that_cannot_log_in(change):
    """With no ``credential_validator``, refresh gives no new tokens to an inactive or deleted user."""
    user = get_user_model().objects.create_user("erin", password="right-password")
    api = BoltAPI()
    JWTAuthViews(
        store=InMemoryRevocation(),
        secret="a-secure-test-secret-that-is-long-enough",
        secure_cookies=False,
    ).register(api)

    with TestClient(api) as client:
        assert client.post("/auth/login", json={"username": "erin", "password": "right-password"}).status_code == 200
        headers = {"Sec-Fetch-Site": "none"}
        assert client.post("/auth/refresh", headers=headers).status_code == 200
        old_refresh = client.cookies.get("refresh_token")

        if change == "inactive":
            get_user_model().objects.filter(pk=user.pk).update(is_active=False)
        else:
            user.delete()
        refused = client.post("/auth/refresh", headers=headers)

        assert refused.status_code == 401, refused.text
        assert refused.json()["detail"] == "Invalid token"
        assert client.cookies.get("refresh_token") == old_refresh


@pytest.mark.parametrize("family", [{}, {"fam": ""}], ids=["no-fam", "empty-fam"])
def test_refresh_token_without_a_family_cannot_log_out(family):
    """The refresh route rejects a token with no family. This token must not end a live session."""
    now = int(time.time())
    claims = {"sub": "view-user", "typ": "refresh", "jti": "x1", "ver": 0, "iat": now, "exp": now + 600, **family}
    no_family = jwt.encode(claims, SECRET, algorithm="HS256")

    with TestClient(_views_api(secure_cookies=False)) as client:
        client.post("/auth/login", json=LOGIN)
        live = client.cookies.get("refresh_token")

        paths = ("/auth/logout", "/auth/logout-all", "/auth/refresh")
        responses = {path: _post_with_refresh(client, path, no_family) for path in paths}
        assert {path: (r.status_code, r.json()) for path, r in responses.items()} == dict.fromkeys(
            paths, (401, {"detail": "Invalid token"})
        )
        assert _post_with_refresh(client, "/auth/refresh", live).status_code == 200


def test_refresh_token_without_a_version_has_version_zero():
    """The refresh route reads a token with no ``ver`` claim as version 0. The logout routes do the same."""
    now = int(time.time())
    claims = {"sub": "view-user", "typ": "refresh", "fam": "family-1", "iat": now, "exp": now + 600}
    first, second = (jwt.encode({**claims, "jti": jti}, SECRET, algorithm="HS256") for jti in ("jti-1", "jti-2"))

    with TestClient(_views_api()) as client:
        # The user has version 0, so the token is live. This logout-all gives the user version 1.
        assert _post_with_refresh(client, "/auth/logout-all", first).status_code == 200
        # Version 0 is now old.
        assert _post_with_refresh(client, "/auth/logout-all", second).status_code == 401
        assert _post_with_refresh(client, "/auth/refresh", second).status_code == 401


MALFORMED_REFRESH_CLAIMS = {
    "ver-string": ({"ver": "0"}, ("/auth/refresh", "/auth/logout", "/auth/logout-all")),
    "ver-fraction": ({"ver": 0.5}, ("/auth/refresh", "/auth/logout", "/auth/logout-all")),
    "ver-null": ({"ver": None}, ("/auth/refresh", "/auth/logout", "/auth/logout-all")),
    "fam-number": ({"fam": 7}, ("/auth/refresh", "/auth/logout", "/auth/logout-all")),
    "fam-array": ({"fam": ["family-1"]}, ("/auth/refresh", "/auth/logout", "/auth/logout-all")),
    # Only the refresh route reads `oat` and `amr`.
    "oat-string": ({"oat": "1"}, ("/auth/refresh",)),
    "oat-null": ({"oat": None}, ("/auth/refresh",)),
    "amr-string": ({"amr": "pwd"}, ("/auth/refresh",)),
    "amr-mixed-array": ({"amr": ["pwd", 1]}, ("/auth/refresh",)),
}


@pytest.mark.parametrize("name", list(MALFORMED_REFRESH_CLAIMS))
def test_a_route_that_reads_a_malformed_claim_refuses_the_token(name):
    """Bolt accepts a token with a claim in another JSON form. Each route that reads that claim refuses it."""
    changes, paths = MALFORMED_REFRESH_CLAIMS[name]
    now = int(time.time())
    claims = {
        "sub": "view-user",
        "typ": "refresh",
        "jti": "jti-1",
        "fam": "family-1",
        "ver": 0,
        "oat": now,
        "amr": ["pwd"],
        "iat": now,
        "exp": now + 600,
    }
    malformed = jwt.encode({**claims, **changes}, SECRET, algorithm="HS256")

    with TestClient(_views_api()) as client:
        responses = {path: _post_with_refresh(client, path, malformed) for path in paths}
        assert {path: (r.status_code, r.json()) for path, r in responses.items()} == dict.fromkeys(
            paths, (401, {"detail": "Invalid token"})
        )
        # The user has version 0 still, so the same token with valid claims is live.
        valid = jwt.encode({**claims, "jti": "jti-2"}, SECRET, algorithm="HS256")
        assert _post_with_refresh(client, "/auth/refresh", valid).status_code == 200


def _orm_views_api() -> BoltAPI:
    api = BoltAPI()

    async def validate(request, credentials):
        return User()

    JWTAuthViews(store=DjangoORMRevocation(), secret=SECRET, credential_validator=validate).register(api)
    return api


def _refresh_token(**changes) -> str:
    now = int(time.time())
    claims = {"sub": "view-user", "typ": "refresh", "jti": "jti-1", "fam": "family-1", "ver": 0, "iat": now}
    return jwt.encode({**claims, "exp": now + 600, **changes}, SECRET, algorithm="HS256")


LIFECYCLE_PATHS = ("/auth/refresh", "/auth/logout", "/auth/logout-all")


@pytest.mark.parametrize(
    "changes",
    [
        {"exp": 1e300},
        {"exp": 2**62},
        {"exp": 253402300800},
        {"nbf": -62135596801},
        {"iat": -1e300},
        {"iat": 253402300800},
    ],
    ids=["exp-1e300", "exp-2-62", "exp-year-10000", "nbf-year-0", "iat-negative-1e300", "iat-year-10000"],
)
@pytest.mark.parametrize("path", LIFECYCLE_PATHS)
def test_a_time_that_a_datetime_cannot_hold_gets_a_401(changes, path):
    """The store keeps an entry until a ``datetime``. Such an ``exp`` gave a 500 with ``DjangoORMRevocation``."""
    with TestClient(_orm_views_api()) as client:
        response = _post_with_refresh(client, path, _refresh_token(**changes))
        expired = _post_with_refresh(client, path, _refresh_token(exp=int(time.time()) - 600))
        assert response.status_code == 401
        assert (response.json(), response.headers.get("www-authenticate")) == (
            expired.json(),
            expired.headers.get("www-authenticate"),
        )
        assert not RevokedToken.objects.exists()
        # Nothing consumed the token: the same jti with a valid exp still works.
        assert _post_with_refresh(client, path, _refresh_token()).status_code == 200


@pytest.mark.parametrize("path", LIFECYCLE_PATHS)
def test_an_exp_in_the_last_second_of_a_datetime_works_with_the_orm_store(path):
    """``exp`` plus the leeway is after the year 9999. The store entry ends in the year 9999."""
    with TestClient(_orm_views_api()) as client:
        assert _post_with_refresh(client, path, _refresh_token(exp=253402300799)).status_code == 200


class RecordingBackend(ModelBackend):
    """Django auth backend that keeps the request that each login attempt passes."""

    requests: ClassVar[list] = []

    async def aauthenticate(self, request, username=None, password=None, **kwargs):
        type(self).requests.append(request)
        return await super().aauthenticate(request, username=username, password=password, **kwargs)


@pytest.mark.django_db(transaction=True)
def test_default_login_checks_the_django_user(settings):
    """With no ``credential_validator``, login uses Django ``authenticate`` and the user table."""
    backend_path = "tests.test_jwt_auth_views.RecordingBackend"
    settings.AUTHENTICATION_BACKENDS = [backend_path]
    # Django imports the backend by its path. Read the list from the class that Django uses.
    recorded_requests = import_string(backend_path).requests
    recorded_requests.clear()
    get_user_model().objects.create_user("carol", password="right-password")
    get_user_model().objects.create_user("dave", password="right-password", is_active=False)

    api = BoltAPI()
    JWTAuthViews(
        store=InMemoryRevocation(),
        secret="a-secure-test-secret-that-is-long-enough",
        secure_cookies=False,
    ).register(api)

    with TestClient(api) as client:
        wrong_password = client.post("/auth/login", json={"username": "carol", "password": "wrong"})
        unknown_user = client.post("/auth/login", json={"username": "nobody", "password": "right-password"})
        inactive_user = client.post("/auth/login", json={"username": "dave", "password": "right-password"})
        assert [wrong_password.status_code, unknown_user.status_code, inactive_user.status_code] == [401] * 3
        assert not client.cookies.get("access_token")

        recorded_requests.clear()
        login = client.post("/auth/login", json={"username": "carol", "password": "right-password"})

        assert login.status_code == 200
        assert client.cookies.get("access_token")
        assert client.cookies.get("refresh_token")
    # The login passes the request of the client to Django, for backends that read it.
    assert len(recorded_requests) == 1
    assert recorded_requests[0] is not None


@pytest.mark.parametrize("name", ["__Host-refresh", "__host-refresh"])
def test_a_host_prefixed_refresh_cookie_keeps_the_root_path(name):
    """A browser refuses a ``__Host-`` cookie with a path other than ``/`` (RFC 6265bis, section 4.1.3.2)."""
    api = _views_api(BoltAPI(prefix="/api"), prefix="", refresh_cookie=name)

    with TestClient(api) as client:
        login = client.post("/api/login", json=LOGIN, headers={"X-Forwarded-Proto": "https"})
        assert login.status_code == 200, login.text
        cookies = [c.split("; ") for c in login.headers.get_list("set-cookie") if c.startswith(f"{name}=")]
        # One cookie: no cookie of an earlier version expires, because its path was "/" too.
        assert len(cookies) == 1
        assert "Path=/" in cookies[0]
        assert "Max-Age=0" not in cookies[0]

        # The cookie is Secure, so the client of the test keeps it only when the test puts it in the jar.
        client.cookies.set(name, cookies[0][0].split("=", 1)[1], domain="testserver.local")
        logout = client.post("/api/logout", headers=NO_CSRF_ORIGIN)
        assert logout.status_code == 200, logout.text
        expired = [c.split("; ") for c in logout.headers.get_list("set-cookie") if c.startswith(f"{name}=")]
        assert [[a for a in c if a.startswith("Path=")] for c in expired] == [["Path=/"]]
        # A browser ignores the delete of a "__Host-" cookie with no Secure, in any letter case.
        assert all("Secure" in c for c in expired)
