"""Pass complete JSON claims to and from the Rust JWT implementation."""

from __future__ import annotations

from calendar import timegm
from datetime import datetime
from typing import Any

import msgspec

from .._core import JwtSigner, decode_jwt


def _key_bytes(secret: str | bytes) -> bytes:
    return secret.encode() if isinstance(secret, str) else secret


class Signer:
    """Use one key and header for all tokens in an issuance."""

    __slots__ = ("_signer",)

    def __init__(self, secret: str | bytes, algorithm: str, headers: dict[str, Any] | None = None):
        encoded = msgspec.json.encode({"typ": "JWT", "alg": algorithm, **headers}) if headers else None
        self._signer = JwtSigner(_key_bytes(secret), algorithm, encoded)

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
    payload = decode_jwt(token, _key_bytes(secret), algorithm, audience or None, issuer or None, verify_exp, verify_nbf)
    return msgspec.json.decode(payload)
