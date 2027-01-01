"""Pass complete JSON claims to and from the Rust JWT implementation."""

from __future__ import annotations

import warnings
from calendar import timegm
from datetime import datetime
from typing import Any

import msgspec

from .._core import JwtSigner, decode_jwt

_DEPRECATED_CURVES = {"ES256": "P-256", "EdDSA": "Ed25519"}
_HMAC_MIN_BYTES = {"HS256": 32, "HS384": 48, "HS512": 64}


class JWTKeyWarning(UserWarning):
    """Bolt uses a deprecated JWT curve or a short HMAC secret."""


def warn_for_key(algorithm: str, secret: str | bytes | None) -> None:
    """Check the configured algorithm. Never take the algorithm from a token."""
    if curve := _DEPRECATED_CURVES.get(algorithm):
        warnings.warn(
            f"JWT {algorithm} uses {curve}, which NIST deprecated. "
            "Migrate signing keys before January 1, 2028. "
            "See https://csrc.nist.gov/projects/crypto-transitions/timelines",
            JWTKeyWarning,
            stacklevel=2,
        )
    elif secret is not None and (minimum := _HMAC_MIN_BYTES.get(algorithm)):
        key = secret.encode() if isinstance(secret, str) else secret
        if len(key) < minimum:
            warnings.warn(
                f"JWT {algorithm} uses a short HMAC key. Use at least {minimum} bytes of random key material (RFC 7518 §3.2).",
                JWTKeyWarning,
                stacklevel=2,
            )


def key_bytes(secret: str | bytes, algorithm: str) -> bytes:
    key = secret.encode() if isinstance(secret, str) else secret
    warn_for_key(algorithm, key)
    return key


class Signer:
    """Use one key and header for all tokens in an issuance."""

    __slots__ = ("_signer",)

    def __init__(self, secret: str | bytes, algorithm: str, headers: dict[str, Any] | None = None):
        encoded = msgspec.json.encode({"typ": "JWT", "alg": algorithm, **headers}) if headers else None
        self._signer = JwtSigner(key_bytes(secret, algorithm), algorithm, encoded)

    def encode(self, claims: dict[str, Any]) -> str:
        # The user and pair helpers accept a datetime for the optional nbf claim.
        nbf = claims.get("nbf")
        if isinstance(nbf, datetime):
            claims = {**claims, "nbf": timegm(nbf.utctimetuple())}
        return self._signer.encode(msgspec.json.encode(claims))


def decode(
    token: str,
    secret: str | bytes,
    algorithm: str,
    audience: str | None,
    issuer: str | None,
    verify_exp: bool,
    verify_nbf: bool,
) -> dict[str, Any]:
    payload = decode_jwt(
        token, key_bytes(secret, algorithm), algorithm, audience or None, issuer or None, verify_exp, verify_nbf
    )
    return msgspec.json.decode(payload)
