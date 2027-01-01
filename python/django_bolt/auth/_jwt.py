"""Pass complete JSON claims to and from the Rust JWT implementation."""

from __future__ import annotations

import os
import sys
import threading
import warnings
from calendar import timegm
from datetime import datetime
from typing import Any

import msgspec

from .._core import JwtSigner, decode_jwt

_DEPRECATED_CURVES = {"ES256": "P-256", "EdDSA": "Ed25519"}
_HMAC_MIN_BYTES = {"HS256": 32, "HS384": 48, "HS512": 64}

# Each algorithm has at most one key issue. Store only the algorithm name.
_warned_algorithms: set[str] = set()
_warning_lock = threading.RLock()


def _reset_key_warnings() -> None:
    global _warning_lock
    _warning_lock = threading.RLock()
    _warned_algorithms.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_key_warnings)


class JWTKeyWarning(UserWarning):
    """Bolt uses a deprecated JWT curve or a short HMAC secret."""


def warn_for_key(algorithm: str, secret: str | bytes | None) -> None:
    """Warn once per process for each configured algorithm with a key issue."""
    if algorithm in _warned_algorithms:
        return
    if curve := _DEPRECATED_CURVES.get(algorithm):
        message = (
            f"JWT {algorithm} uses {curve}, which NIST deprecated. "
            "Migrate signing keys before January 1, 2028. "
            "See https://csrc.nist.gov/projects/crypto-transitions/timelines"
        )
    elif secret is not None and (minimum := _HMAC_MIN_BYTES.get(algorithm)):
        key = secret.encode() if isinstance(secret, str) else secret
        if len(key) >= minimum:
            return
        message = (
            f"JWT {algorithm} uses a short HMAC key. "
            f"Use at least {minimum} bytes of random key material (RFC 7518 §3.2)."
        )
    else:
        return

    with _warning_lock:
        if algorithm not in _warned_algorithms:
            # A warning that raises an exception must also raise on a retry.
            # Use our process-local set instead of the caller's inherited warning registry.
            caller = sys._getframe(1)
            warnings.warn_explicit(
                message,
                JWTKeyWarning,
                filename=caller.f_code.co_filename,
                lineno=caller.f_lineno,
                module=caller.f_globals["__name__"],
                registry={},
            )
            _warned_algorithms.add(algorithm)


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
