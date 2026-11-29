"""Ready-made cookie-based JWT lifecycle endpoints."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import msgspec
from django.contrib.auth import aauthenticate
from django.core.exceptions import ImproperlyConfigured

from django_bolt.exceptions import HTTPException
from django_bolt.responses import JSON

from .backends import JWTAuthentication, www_authenticate_challenge
from .guards import IsAuthenticated
from .revocation import ReservedJtiError
from .tokens import (
    DEFAULT_REFRESH_TTL,
    TokenRotationError,
    create_token_pair,
    rotate_refresh_token,
    set_token_cookies,
)


class LoginCredentials(msgspec.Struct):
    """Default request body accepted by :class:`JWTAuthViews`."""

    username: str
    password: str


CredentialValidator = Callable[[Any, LoginCredentials], Awaitable[Any | None]]

# The characters that stay as they are: each visible ASCII character. The path
# of the request is already percent-encoded, and a browser compares the cookie
# path with that text. Each control, space and non-ASCII character is encoded.
_COOKIE_PATH_SAFE = "".join(chr(code) for code in range(0x21, 0x7F))


def _refresh_cookie_path(request: Any) -> str:
    """Give the path of the refresh cookie: the parent of the path of this route.

    The four routes are siblings, so their parent is the path that the browser
    requests. It includes the API prefix, the prefixes of ``mount()`` and of the
    URLconf, and ``FORCE_SCRIPT_NAME``. The path keeps the text that the client
    sent, because a browser compares the cookie path with that text.
    """
    parent = request.path.rstrip("/").rpartition("/")[0]
    if ";" in parent:
        # A cookie path cannot hold ";" (RFC 6265, section 4.1.1), and an encoded ";"
        # does not match the path of the browser. The nearest parent path with no ";"
        # covers the routes too.
        parent = parent[: parent.index(";")].rpartition("/")[0]
    return quote(parent, safe=_COOKIE_PATH_SAFE) or "/"


class JWTAuthViews:
    """Register conventional login, refresh, logout, and logout-all routes.

    Applications with different credential requirements can replace
    ``credential_validator`` while retaining consistent cookie, rotation,
    revocation, error, and OpenAPI behavior.

    Args:
        secret: The key that signs the tokens. The default is Django's
            ``SECRET_KEY``. With an asymmetric ``algorithm``, this is the PEM
            private key.
        algorithm: The JWT algorithm (default ``HS256``).
        public_key: The PEM public key that verifies the tokens of an
            asymmetric ``algorithm``. ``secret`` is then the private key that
            signs them. Do not set it with an HMAC algorithm (``HS*``).
        kid: An optional key identifier for the header of each token.

    Raises:
        ImproperlyConfigured: The keys do not match ``algorithm``.
    """

    def __init__(
        self,
        *,
        store: Any,
        secret: str | None = None,
        algorithm: str = "HS256",
        public_key: str | None = None,
        kid: str | None = None,
        prefix: str = "/auth",
        access_cookie: str = "access_token",
        refresh_cookie: str = "refresh_token",
        secure_cookies: bool = True,
        credential_validator: CredentialValidator | None = None,
    ) -> None:
        if algorithm.startswith("HS"):
            if public_key is not None:
                raise ImproperlyConfigured(
                    "JWTAuthViews accepts 'public_key' only with an asymmetric algorithm. "
                    f"{algorithm!r} signs and verifies with 'secret'. "
                    "Remove 'public_key', or set 'algorithm' to an asymmetric algorithm such as 'RS256'."
                )
        elif secret is None or public_key is None:
            raise ImproperlyConfigured(
                f"JWTAuthViews with the asymmetric algorithm {algorithm!r} requires 'secret' and 'public_key'. "
                "Pass the PEM private key as 'secret' and the PEM public key as 'public_key'."
            )
        self.store = store
        self.secret = secret
        self.algorithm = algorithm
        self.public_key = public_key
        self.kid = kid
        self.prefix = prefix.rstrip("/")
        # A browser refuses a "__Host-" cookie with a path other than "/" (RFC 6265bis,
        # section 4.1.3.2), so such a cookie keeps the root path.
        self._host_cookie = refresh_cookie.lower().startswith("__host-")
        # Earlier versions set the refresh cookie at this path, also under a prefix.
        self._legacy_refresh_path = "/" if self._host_cookie else quote(self.prefix, safe=_COOKIE_PATH_SAFE) or "/"
        self.access_cookie = access_cookie
        self.refresh_cookie = refresh_cookie
        self.secure_cookies = secure_cookies
        self.credential_validator = credential_validator or self._authenticate

    async def _authenticate(self, request: Any, credentials: LoginCredentials) -> Any | None:
        return await aauthenticate(request=request, username=credentials.username, password=credentials.password)

    def _expire_legacy_refresh_cookie(self, response: JSON, refresh_path: str) -> JSON:
        # A browser keeps a cookie of an earlier version next to the new one, and then
        # sends both. Bolt refuses a request with two cookies of one name, so refresh and
        # logout would answer 401. Expire the old cookie when its path is not the new path.
        if refresh_path != self._legacy_refresh_path:
            response.delete_cookie(self.refresh_cookie, path=self._legacy_refresh_path)
        return response

    def _refresh_path(self, request: Any) -> str:
        return "/" if self._host_cookie else _refresh_cookie_path(request)

    def _token_response(self, request: Any, pair: Any) -> JSON:
        refresh_path = self._refresh_path(request)
        return set_token_cookies(
            self._expire_legacy_refresh_cookie(JSON({"ok": True}), refresh_path),
            pair,
            access_cookie=self.access_cookie,
            refresh_cookie=self.refresh_cookie,
            refresh_path=refresh_path,
            secure=self.secure_cookies,
        )

    def _clear_cookies(self, request: Any, response: JSON) -> JSON:
        refresh_path = self._refresh_path(request)
        response.delete_cookie(self.access_cookie, path="/")
        response.delete_cookie(self.refresh_cookie, path=refresh_path)
        return self._expire_legacy_refresh_cookie(response, refresh_path)

    async def _token_live(self, claims: dict[str, Any], user_id: str) -> bool:
        # The Rust layer gives ``fam`` as a str and ``ver`` as an int, or leaves the claim out.
        # It gives a claim of another JSON form as None, and None fails each test below.
        fam = claims.get("fam")
        try:
            return bool(
                fam
                and not await self.store.is_revoked(claims["jti"])
                and not await self.store.is_family_revoked(fam)
                and claims.get("ver", 0) == await self.store.get_user_version(user_id)
            )
        except ReservedJtiError:
            # The store refuses the jti, the family or the user id, for example a key that it cannot keep.
            # Such a token is not live, so it gets the same 401 as a revoked token.
            return False

    async def _require_live_refresh(self, request: Any) -> dict[str, Any]:
        """Reject a refresh token that ``/refresh`` also rejects.

        A used, revoked or old-version token must not end the sessions of live tokens.
        The refresh route cannot rotate a token with no family, so this token gets the same 401.
        """
        claims = request["context"]["auth_claims"]
        if not await self._token_live(claims, request["context"]["user_id"]):
            raise HTTPException(status_code=401, detail="Invalid token")
        return claims

    def register(self, api: Any) -> None:
        """Attach the four lifecycle routes to a :class:`BoltAPI`."""
        # JWTAuthentication accepts one key: the public key of an asymmetric algorithm, or the HMAC secret.
        verification_key = {"secret": self.secret} if self.public_key is None else {"public_key": self.public_key}
        refresh_auth = JWTAuthentication(
            **verification_key,
            algorithms=[self.algorithm],
            cookie=self.refresh_cookie,
            token_type="refresh",
            require_jti=True,
        )

        # The login route has no auth backend, so Rust has no challenge for its 401.
        # The 401 names the scheme of the tokens that the route gives (RFC 9110 section 15.5.2).
        login_challenge = {"WWW-Authenticate": www_authenticate_challenge([refresh_auth])}

        # A custom credential_validator can return a user that is not a row of
        # the Django user model. Bolt cannot load that user from the token.
        check_user = self.credential_validator == self._authenticate

        @api.post(f"{self.prefix}/login", tags=["auth"], summary="Log in")
        async def login(request: Any, credentials: LoginCredentials):
            user = await self.credential_validator(request, credentials)
            if user is None or not getattr(user, "is_active", True):
                raise HTTPException(status_code=401, detail="Invalid credentials", headers=login_challenge)
            user_id = str(user.pk)
            version = await self.store.get_user_version(user_id)
            pair = create_token_pair(
                user,
                secret=self.secret,
                algorithm=self.algorithm,
                kid=self.kid,
                version=version,
                method="pwd",
            )
            return self._token_response(request, pair)

        @api.post(
            f"{self.prefix}/refresh",
            auth=[refresh_auth],
            guards=[IsAuthenticated()],
            tags=["auth"],
            summary="Refresh tokens",
        )
        async def refresh(request: Any):
            # The default login accepts only an active Django user. Thus, refresh
            # gives no new tokens when that user is inactive or has no row.
            if check_user and await request.auser() is None:
                raise HTTPException(status_code=401, detail="Invalid token")
            try:
                pair = await rotate_refresh_token(
                    request["context"]["auth_claims"],
                    store=self.store,
                    secret=self.secret,
                    algorithm=self.algorithm,
                    kid=self.kid,
                )
            except TokenRotationError:
                raise HTTPException(status_code=401, detail="Invalid token") from None
            return self._token_response(request, pair)

        @api.post(
            f"{self.prefix}/logout",
            auth=[refresh_auth],
            guards=[IsAuthenticated()],
            tags=["auth"],
            summary="Log out",
        )
        async def logout(request: Any):
            claims = await self._require_live_refresh(request)
            # A refresh in a second process can replace this token before the family is revoked.
            # The replacement expires after this token. The entry must live as long as the
            # replacement, as for a token that comes back in ``rotate_refresh_token``.
            family_exp = max(int(time.time()) + DEFAULT_REFRESH_TTL, claims["exp"])
            await self.store.revoke_family(claims["fam"], exp=family_exp)
            return self._clear_cookies(request, JSON({"ok": True}))

        @api.post(
            f"{self.prefix}/logout-all",
            auth=[refresh_auth],
            guards=[IsAuthenticated()],
            tags=["auth"],
            summary="Log out everywhere",
        )
        async def logout_all(request: Any):
            await self._require_live_refresh(request)
            await self.store.bump_user_version(request["context"]["user_id"])
            return self._clear_cookies(request, JSON({"ok": True}))
