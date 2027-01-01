"""
Integration tests for the Rust JWT validation loop.

Covers behavior that real-world identity providers depend on:
- Asymmetric algorithms (RS256/ES256) verified against a PEM public key
  passed as ``secret`` (issue #261).
- Non-string JOSE header extension parameters, which RFC 7515 §4.1.11
  permits and providers emit (Clerk: ``"oiat": <int>``, Auth0:
  ``"gty": [...]``). These previously failed before signature
  verification even ran.
- ``aud`` as a string or an array, and ``aud``-bearing tokens not being
  rejected when no audience is configured.
- The full configured algorithm list being honored (not just the first).
- Algorithm-confusion attacks (HS token against an RS-configured route).
- Invalid auth configuration failing at startup instead of silently
  serving unauthenticated routes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import textwrap
import time
import warnings

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from django.core.exceptions import ImproperlyConfigured

from django_bolt import BoltAPI
from django_bolt.auth import IsAuthenticated, JWTAuthentication, JWTKeyWarning, Token
from django_bolt.auth._jwt import _reset_key_warnings
from django_bolt.testing import TestClient

HS_SECRET = "asymmetric-test-secret"


def _pem_pair(private_key):
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


RSA_PRIVATE_PEM, RSA_PUBLIC_PEM = _pem_pair(rsa.generate_private_key(public_exponent=65537, key_size=2048))
EC_PRIVATE_PEM, EC_PUBLIC_PEM = _pem_pair(ec.generate_private_key(ec.SECP256R1()))


def make_token(algorithm, key, *, headers=None, **claims):
    payload = {"sub": "user123", "exp": int(time.time()) + 3600, "iat": int(time.time())}
    payload.update(claims)
    return jwt.encode(payload, key, algorithm=algorithm, headers=headers)


@pytest.fixture(scope="module")
def client():
    api = BoltAPI()

    def add_route(path, auth_backend):
        @api.get(path, auth=[auth_backend], guards=[IsAuthenticated()])
        async def endpoint(request: dict):
            context = request["context"]
            return {"user_id": context["user_id"], "claims": context.get("auth_claims", {})}

    add_route("/hs256", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256"]))
    add_route("/hs256-jti", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256"], require_jti=True))
    add_route("/hs-multi", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256", "HS384"]))
    add_route("/hs256-aud", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256"], audience="api"))
    add_route("/rs256", JWTAuthentication(secret=RSA_PUBLIC_PEM, algorithms=["RS256"]))
    # public_key= is the preferred spelling for asymmetric keys.
    add_route("/rs256-pubkey", JWTAuthentication(public_key=RSA_PUBLIC_PEM, algorithms=["RS256"]))
    add_route("/es256", JWTAuthentication(secret=EC_PUBLIC_PEM, algorithms=["ES256"]))
    # Short leeway route for exp-skew testing.
    add_route("/hs256-noleeway", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256"], leeway=0))
    # Token-type separation: access route (default) vs refresh route.
    add_route("/refresh-only", JWTAuthentication(secret=HS_SECRET, algorithms=["HS256"], token_type="refresh"))

    with TestClient(api) as test_client:
        yield test_client


def get(client, path, token):
    return client.get(path, headers={"Authorization": f"Bearer {token}"})


class TestNonStringHeaderExtras:
    """RFC 7515 §4.1.11: header extension params may be any JSON type."""

    def test_integer_header_extra_hs256(self, client):
        # Clerk-style numeric header param.
        token = make_token("HS256", HS_SECRET, headers={"oiat": 1784025590})
        response = get(client, "/hs256", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"

    def test_array_header_extra_hs256(self, client):
        # Auth0-style array header param.
        token = make_token("HS256", HS_SECRET, headers={"gty": ["authorization_code", "refresh_token"]})
        response = get(client, "/hs256", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"

    def test_integer_header_extra_rs256(self, client):
        # The full Clerk repro: RS256 + numeric header extension param.
        token = make_token("RS256", RSA_PRIVATE_PEM, headers={"oiat": 1784025590})
        response = get(client, "/rs256", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"


class TestAsymmetricAlgorithms:
    def test_rs256_valid_token(self, client):
        # Issue #261 repro: PEM public key as `secret`, RS256 token.
        token = make_token("RS256", RSA_PRIVATE_PEM)
        response = get(client, "/rs256", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"

    def test_rs256_tampered_token(self, client):
        token = make_token("RS256", RSA_PRIVATE_PEM)
        header, payload, signature = token.split(".")
        tampered_signature = signature[:-2] + ("AA" if not signature.endswith("AA") else "BB")
        response = get(client, "/rs256", f"{header}.{payload}.{tampered_signature}")
        assert response.status_code == 401

    def test_rs256_missing_token(self, client):
        response = client.get("/rs256")
        assert response.status_code == 401

    def test_rs256_expired_token(self, client):
        token = make_token("RS256", RSA_PRIVATE_PEM, exp=int(time.time()) - 3600)
        response = get(client, "/rs256", token)
        assert response.status_code == 401

    def test_es256_valid_token(self, client):
        token = make_token("ES256", EC_PRIVATE_PEM)
        response = get(client, "/es256", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"

    def test_hs256_token_rejected_on_rs256_route(self, client):
        # Algorithm-confusion attack: HMAC token signed with the public PEM
        # as the shared secret must not verify against an RS256 backend.
        # Built by hand because PyJWT itself refuses to sign HMAC with a
        # public key — the attacker has no such scruples.
        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

        header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        payload = b64url(json.dumps({"sub": "user123", "exp": int(time.time()) + 3600}).encode())
        message = f"{header}.{payload}"
        signature = b64url(hmac.new(RSA_PUBLIC_PEM.encode(), message.encode(), hashlib.sha256).digest())
        response = get(client, "/rs256", f"{message}.{signature}")
        assert response.status_code == 401


class TestAudience:
    def test_aud_array_matching_configured_audience(self, client):
        token = make_token("HS256", HS_SECRET, aud=["api", "web"])
        response = get(client, "/hs256-aud", token)
        assert response.status_code == 200
        assert response.json()["claims"]["aud"] == ["api", "web"]

    def test_aud_string_matching_configured_audience(self, client):
        token = make_token("HS256", HS_SECRET, aud="api")
        response = get(client, "/hs256-aud", token)
        assert response.status_code == 200

    def test_aud_mismatch_rejected(self, client):
        token = make_token("HS256", HS_SECRET, aud=["mobile"])
        response = get(client, "/hs256-aud", token)
        assert response.status_code == 401

    def test_missing_aud_rejected_when_audience_configured(self, client):
        token = make_token("HS256", HS_SECRET)
        response = get(client, "/hs256-aud", token)
        assert response.status_code == 401

    def test_aud_claim_ignored_when_no_audience_configured(self, client):
        # Auth0 access tokens always carry aud; a backend without a
        # configured audience must not reject them.
        token = make_token("HS256", HS_SECRET, aud="https://some.api")
        response = get(client, "/hs256", token)
        assert response.status_code == 200


class TestAlgorithmList:
    def test_second_configured_algorithm_accepted(self, client):
        token = make_token("HS384", HS_SECRET)
        response = get(client, "/hs-multi", token)
        assert response.status_code == 200

    def test_unlisted_algorithm_rejected(self, client):
        token = make_token("HS384", HS_SECRET)
        response = get(client, "/hs256", token)
        assert response.status_code == 401


class TestRequiredJti:
    def test_missing_jti_rejected_without_revocation_handler(self, client):
        response = get(client, "/hs256-jti", make_token("HS256", HS_SECRET))
        assert response.status_code == 401

    def test_present_jti_accepted(self, client):
        response = get(client, "/hs256-jti", make_token("HS256", HS_SECRET, jti="token-1"))
        assert response.status_code == 200


class TestPublicKeyParam:
    def test_public_key_param_verifies_rs256(self, client):
        token = make_token("RS256", RSA_PRIVATE_PEM)
        response = get(client, "/rs256-pubkey", token)
        assert response.status_code == 200
        assert response.json()["user_id"] == "user123"

    def test_secret_and_public_key_together_rejected(self):
        with pytest.raises(ImproperlyConfigured, match="not both"):
            JWTAuthentication(secret=HS_SECRET, public_key=RSA_PUBLIC_PEM, algorithms=["RS256"])


class TestLeeway:
    def test_recently_expired_token_accepted_within_default_leeway(self, client):
        # Expired 30s ago — inside the default 60s leeway.
        token = make_token("HS256", HS_SECRET, exp=int(time.time()) - 30)
        response = get(client, "/hs256", token)
        assert response.status_code == 200

    def test_recently_expired_token_rejected_with_zero_leeway(self, client):
        token = make_token("HS256", HS_SECRET, exp=int(time.time()) - 30)
        response = get(client, "/hs256-noleeway", token)
        assert response.status_code == 401

    def test_negative_leeway_rejected(self):
        with pytest.raises(ImproperlyConfigured, match="leeway"):
            JWTAuthentication(secret=HS_SECRET, leeway=-1)


class TestTokenTypeSeparation:
    def test_refresh_token_rejected_on_access_route(self, client):
        token = make_token("HS256", HS_SECRET, typ="refresh")
        response = get(client, "/hs256", token)
        assert response.status_code == 401

    def test_access_token_accepted_on_access_route(self, client):
        token = make_token("HS256", HS_SECRET, typ="access")
        response = get(client, "/hs256", token)
        assert response.status_code == 200

    def test_refresh_token_accepted_on_refresh_route(self, client):
        token = make_token("HS256", HS_SECRET, typ="refresh")
        response = get(client, "/refresh-only", token)
        assert response.status_code == 200

    def test_access_token_rejected_on_refresh_route(self, client):
        # A normal access token (no typ) must not satisfy a refresh endpoint.
        token = make_token("HS256", HS_SECRET)
        response = get(client, "/refresh-only", token)
        assert response.status_code == 401


class TestStartupValidation:
    """Invalid auth config must fail loudly at registration, not serve
    routes with the misconfigured backend silently dropped."""

    def _make_api(self, auth_backend):
        api = BoltAPI()

        @api.get("/x", auth=[auth_backend], guards=[IsAuthenticated()])
        async def endpoint():
            return {"ok": True}

        return api

    def test_ed25519_route_requires_a_public_key(self):
        private, _ = _pem_pair(ed25519.Ed25519PrivateKey.generate())
        api = self._make_api(JWTAuthentication(public_key=private, algorithms=["EdDSA"]))
        with pytest.raises(Exception, match="Invalid Ed25519 public key PEM"), TestClient(api):
            pass

    def test_invalid_pem_for_rs256_fails_startup(self):
        api = self._make_api(JWTAuthentication(secret="not-a-pem", algorithms=["RS256"]))
        with pytest.raises(Exception, match="Invalid RSA public key PEM"), TestClient(api):
            pass

    def test_unknown_algorithm_fails_startup(self):
        api = self._make_api(JWTAuthentication(secret=HS_SECRET, algorithms=["ES512"]))
        with pytest.raises(Exception, match="Unsupported JWT algorithm 'ES512'"), TestClient(api):
            pass

    def test_mixed_key_families_fail_startup(self):
        api = self._make_api(JWTAuthentication(secret=HS_SECRET, algorithms=["HS256", "RS256"]))
        with pytest.raises(Exception, match="mix key families"), TestClient(api):
            pass

    def test_unknown_guard_metadata_fails_startup(self):
        api = self._make_api(JWTAuthentication(secret=HS_SECRET))
        handler_id = next(iter(api._handler_middleware))
        api._handler_middleware[handler_id]["guards"] = [{"type": "unknown-security-guard"}]

        with pytest.raises(Exception, match="Unknown guard type"), TestClient(api):
            pass


@pytest.mark.parametrize(
    ("algorithm", "private", "public"),
    [
        *((alg, RSA_PRIVATE_PEM, RSA_PUBLIC_PEM) for alg in ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512")),
        ("ES256", EC_PRIVATE_PEM, EC_PUBLIC_PEM),
        ("ES384", *_pem_pair(ec.generate_private_key(ec.SECP384R1()))),
        ("EdDSA", *_pem_pair(ed25519.Ed25519PrivateKey.generate())),
    ],
    ids=["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "EdDSA"],
)
def test_asymmetric_token_interop(algorithm, private, public):
    token = Token.create("alice")
    encoded = token.encode(private, algorithm, headers={"kid": "key1"})
    assert jwt.decode(encoded, public, algorithms=[algorithm]) == token.to_dict()
    assert Token.decode(make_token(algorithm, private), public, algorithm).sub == "user123"
    assert Token.decode(encoded, public, algorithm).sub == "alice"


def test_signing_rejects_public_key_as_hmac_secret():
    with pytest.raises(ValueError, match="Failed to encode token"):
        Token.create("alice").encode(RSA_PUBLIC_PEM)


@pytest.mark.parametrize("curve, algorithm", [(ec.SECP256R1(), "ES256"), (ec.SECP384R1(), "ES384")])
def test_traditional_ec_signing(curve, algorithm):
    key = ec.generate_private_key(curve)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()
    _, public = _pem_pair(key)
    signed = Token.create("alice").encode(private, algorithm)
    assert jwt.decode(signed, public, algorithms=[algorithm])["sub"] == "alice"


def test_ssh_public_key_cannot_sign_hmac():
    public = ed25519.Ed25519PrivateKey.generate().public_key()
    ssh = public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    with pytest.raises(ValueError, match="HMAC"):
        Token.create("alice").encode(ssh)


@pytest.mark.parametrize("curve, algorithm", [(ec.SECP256R1(), "ES256"), (ec.SECP384R1(), "ES384")])
@pytest.mark.parametrize(
    "key_format", [serialization.PrivateFormat.PKCS8, serialization.PrivateFormat.TraditionalOpenSSL]
)
def test_token_inspection_with_ec_private_key(curve, algorithm, key_format):
    key = ec.generate_private_key(curve)
    private = key.private_bytes(serialization.Encoding.PEM, key_format, serialization.NoEncryption()).decode()
    encoded = make_token(algorithm, private)
    assert Token.decode(encoded, private, algorithm).sub == "user123"
    other, _ = _pem_pair(ec.generate_private_key(curve))
    with pytest.raises(ValueError, match="signature"):
        Token.decode(encoded, other, algorithm)


def test_token_inspection_with_ed25519_private_key():
    private, _ = _pem_pair(ed25519.Ed25519PrivateKey.generate())
    encoded = make_token("EdDSA", private)
    assert Token.decode(encoded, private, "EdDSA").sub == "user123"
    other, _ = _pem_pair(ed25519.Ed25519PrivateKey.generate())
    with pytest.raises(ValueError, match="signature"):
        Token.decode(encoded, other, "EdDSA")


@pytest.mark.parametrize(
    ("algorithm", "curve", "private", "public"),
    [
        ("ES256", "P-256", EC_PRIVATE_PEM, EC_PUBLIC_PEM),
        ("EdDSA", "Ed25519", *_pem_pair(ed25519.Ed25519PrivateKey.generate())),
    ],
    ids=["ES256", "EdDSA"],
)
def test_deprecated_curve_warns_once_across_configuration_signing_and_inspection(algorithm, curve, private, public):
    _reset_key_warnings()
    with pytest.warns(JWTKeyWarning, match=f"{algorithm}.*{curve}.*NIST") as caught:
        JWTAuthentication(public_key=public, algorithms=[algorithm]).to_metadata()
        assert len(caught) == 1
        encoded = Token.create("alice").encode(private, algorithm)
        assert Token.decode(encoded, public, algorithm).sub == "alice"
    assert len(caught) == 1


@pytest.mark.parametrize(("algorithm", "minimum"), [("HS256", 32), ("HS384", 48), ("HS512", 64)])
def test_hmac_key_warning_counts_bytes(algorithm, minimum):
    _reset_key_warnings()
    key = "é" * (minimum // 2)
    short = key[:-1] + "x"
    with warnings.catch_warnings():
        warnings.simplefilter("error", JWTKeyWarning)
        JWTAuthentication(secret=key, algorithms=[algorithm]).to_metadata()
        assert Token.decode(Token.create("alice").encode(key, algorithm), key, algorithm).sub == "alice"

    with pytest.warns(JWTKeyWarning, match=f"{algorithm}.*{minimum} bytes") as caught:
        encoded = Token.create("alice").encode(short, algorithm)
        assert len(caught) == 1
        assert Token.decode(encoded, short, algorithm).sub == "alice"
        JWTAuthentication(secret="another-short-key", algorithms=[algorithm]).to_metadata()
    assert len(caught) == 1
    assert short not in str(caught[0].message)


def test_short_key_warns_once_for_each_algorithm():
    _reset_key_warnings()
    with pytest.warns(JWTKeyWarning) as caught:
        for _ in range(2):
            JWTAuthentication(secret="short", algorithms=["HS256", "HS384", "HS512"]).to_metadata()
    assert len(caught) == 3
    for algorithm, item in zip(("HS256", "HS384", "HS512"), caught, strict=True):
        assert algorithm in str(item.message)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_worker_warns_once_with_the_default_filter():
    script = textwrap.dedent(
        """
        import os
        import warnings

        from django_bolt.auth import JWTKeyWarning, Token

        warnings.simplefilter("default", JWTKeyWarning)
        token = Token.create("alice")
        token.encode("short")
        token.encode("short")
        pid = os.fork()
        if pid == 0:
            token.encode("short")
            token.encode("short")
            os._exit(0)
        assert os.waitpid(pid, 0)[1] == 0
        token.encode("short")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("JWTKeyWarning: JWT HS256") == 2, result.stderr


def test_key_warning_as_error_keeps_its_category():
    _reset_key_warnings()
    encoded = make_token("ES256", EC_PRIVATE_PEM)
    with warnings.catch_warnings():
        warnings.simplefilter("error", JWTKeyWarning)
        with pytest.raises(JWTKeyWarning):
            Token.create("alice").encode(EC_PRIVATE_PEM, "ES256")
        with pytest.raises(JWTKeyWarning):
            Token.decode(encoded, EC_PUBLIC_PEM, "ES256")


def test_es384_does_not_warn():
    private, public = _pem_pair(ec.generate_private_key(ec.SECP384R1()))
    with warnings.catch_warnings():
        warnings.simplefilter("error", JWTKeyWarning)
        JWTAuthentication(public_key=public, algorithms=["ES384"]).to_metadata()
        encoded = Token.create("alice").encode(private, "ES384")
        assert Token.decode(encoded, public, "ES384").sub == "alice"
