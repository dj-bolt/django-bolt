//! Sign tokens and inspect their claims from Python.

use aws_lc_rs::signature::{
    ECDSA_P256_SHA256_FIXED_SIGNING, ECDSA_P384_SHA384_FIXED_SIGNING, EcdsaKeyPair,
};
use base64::Engine;
use jsonwebtoken::{
    Algorithm, AlgorithmFamily, DecodingKey, EncodingKey, Header, crypto, jwk::Jwk,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde::de::IgnoredAny;

use super::{
    ClaimMode, JwtKeySource, StaticKey, TokenHeader, URL_SAFE_NO_PAD, decoding_key, parse_claims,
    parse_jwt_algorithm, validate_registered_claims, validate_route_claims, verify_compact_jws,
};

/// A public key must never serve as an HMAC secret.
pub(super) fn check_hmac_secret(secret: &[u8]) -> Result<(), &'static str> {
    let key = secret.trim_ascii_start();
    let kind = key
        .split(|b| b.is_ascii_whitespace())
        .next()
        .unwrap_or_default();
    let kind = kind.strip_suffix(b"-cert-v01@openssh.com").unwrap_or(kind);
    let ssh = matches!(
        kind,
        b"ssh-rsa"
            | b"ssh-dss"
            | b"ssh-ed25519"
            | b"ecdsa-sha2-nistp256"
            | b"ecdsa-sha2-nistp384"
            | b"ecdsa-sha2-nistp521"
            | b"sk-ssh-ed25519@openssh.com"
            | b"sk-ecdsa-sha2-nistp256@openssh.com"
            | b"sk-ssh-ed25519"
            | b"sk-ecdsa-sha2-nistp256"
    );
    if key.is_empty() || secret.windows(11).any(|part| part == b"-----BEGIN ") || ssh {
        return Err("JWT HMAC requires a nonempty shared secret, not a PEM or SSH key");
    }
    Ok(())
}

fn signing_key(secret: &[u8], alg: Algorithm) -> Result<EncodingKey, String> {
    match alg.family() {
        AlgorithmFamily::Hmac => {
            check_hmac_secret(secret)?;
            Ok(EncodingKey::from_secret(secret))
        }
        AlgorithmFamily::Rsa => EncodingKey::from_rsa_pem(secret),
        AlgorithmFamily::Ec => {
            if let Ok(key) = EncodingKey::from_ec_pem(secret) {
                return Ok(key);
            }
            let pem = pem::parse(secret).map_err(|_| "Invalid EC private key PEM")?;
            if pem.tag() != "EC PRIVATE KEY" {
                return Err("Expected a PKCS#8 or SEC1 EC private key".into());
            }
            // jsonwebtoken expects PKCS#8. Let AWS-LC read the traditional SEC1 key.
            let signing = match alg {
                Algorithm::ES256 => &ECDSA_P256_SHA256_FIXED_SIGNING,
                Algorithm::ES384 => &ECDSA_P384_SHA384_FIXED_SIGNING,
                _ => return Err("Unsupported EC algorithm".into()),
            };
            let pair = EcdsaKeyPair::from_private_key_der(signing, pem.contents())
                .map_err(|_| "Invalid EC private key for this algorithm")?;
            let pkcs8 = pair
                .to_pkcs8v1()
                .map_err(|_| "Cannot convert EC private key to PKCS#8")?;
            Ok(EncodingKey::from_ec_der(pkcs8.as_ref()))
        }
        AlgorithmFamily::Ed => EncodingKey::from_ed_pem(secret),
    }
    .map_err(|e| format!("Invalid JWT signing key: {e}"))
}

fn verification_key_from_private(
    secret: &[u8],
    algorithm: Algorithm,
) -> Result<DecodingKey, String> {
    let signing = signing_key(secret, algorithm)?;
    Jwk::from_encoding_key(&signing, algorithm)
        .and_then(|jwk| DecodingKey::from_jwk(&jwk))
        .map_err(|e| format!("Cannot derive JWT verification key: {e}"))
}

/// Reuse the encoded header and signing key for both tokens in a pair.
#[pyclass(frozen, module = "django_bolt._core")]
pub struct JwtSigner {
    key: EncodingKey,
    algorithm: Algorithm,
    header: String,
}

#[pymethods]
impl JwtSigner {
    #[new]
    #[pyo3(signature = (secret, algorithm, headers=None))]
    fn new(
        py: Python<'_>,
        secret: &[u8],
        algorithm: &str,
        headers: Option<&[u8]>,
    ) -> PyResult<Self> {
        let alg = parse_jwt_algorithm(algorithm).map_err(PyValueError::new_err)?;
        let header = match headers {
            None => URL_SAFE_NO_PAD.encode(
                serde_json::to_vec(&Header::new(alg))
                    .map_err(|e| PyValueError::new_err(e.to_string()))?,
            ),
            Some(bytes) => {
                let header: TokenHeader = serde_json::from_slice(bytes)
                    .map_err(|e| PyValueError::new_err(format!("Invalid JWT header: {e}")))?;
                if header.alg != algorithm {
                    return Err(PyValueError::new_err(
                        "JWT header cannot change the signing algorithm",
                    ));
                }
                if header.crit || header.unencoded_payload {
                    return Err(PyValueError::new_err("Unsupported JWT header extension"));
                }
                URL_SAFE_NO_PAD.encode(bytes)
            }
        };
        let key = py
            .detach(|| signing_key(secret, alg))
            .map_err(PyValueError::new_err)?;
        Ok(Self {
            key,
            algorithm: alg,
            header,
        })
    }

    fn encode(&self, py: Python<'_>, payload: &[u8]) -> PyResult<String> {
        // Sign the original JSON bytes so large integers retain their precision.
        py.detach(|| {
            if !payload.trim_ascii_start().starts_with(b"{")
                || serde_json::from_slice::<IgnoredAny>(payload).is_err()
            {
                return Err("JWT claims must be a JSON object".to_owned());
            }
            let mut message = self.header.clone();
            message.push('.');
            URL_SAFE_NO_PAD.encode_string(payload, &mut message);
            let signature = crypto::sign(message.as_bytes(), &self.key, self.algorithm)
                .map_err(|e| format!("JWT signing failed: {e}"))?;
            message.push('.');
            message.push_str(&signature);
            Ok(message)
        })
        .map_err(PyValueError::new_err)
    }
}

/// Build the OAuth server's verification key once from its signing key.
#[pyclass(frozen, module = "django_bolt._core")]
pub struct JwtAccessVerifier {
    keys: JwtKeySource,
    algorithm: Algorithm,
    audience: String,
    issuer: String,
}

#[pymethods]
impl JwtAccessVerifier {
    #[new]
    fn new(
        py: Python<'_>,
        secret: &[u8],
        algorithm: &str,
        audience: String,
        issuer: String,
    ) -> PyResult<Self> {
        if audience.trim().is_empty() || issuer.trim().is_empty() {
            return Err(PyValueError::new_err(
                "OAuth requires a nonempty issuer and audience",
            ));
        }
        let algorithm = parse_jwt_algorithm(algorithm).map_err(PyValueError::new_err)?;
        let keys = py
            .detach(|| {
                let key = match algorithm.family() {
                    AlgorithmFamily::Hmac => decoding_key(secret, AlgorithmFamily::Hmac)?,
                    _ => verification_key_from_private(secret, algorithm)?,
                };
                Ok::<_, String>(JwtKeySource::Static(StaticKey::new(key)))
            })
            .map_err(PyValueError::new_err)?;
        Ok(Self {
            keys,
            algorithm,
            audience,
            issuer,
        })
    }

    fn verify<'py>(&self, py: Python<'py>, token: &str) -> Option<Bound<'py, PyBytes>> {
        let bytes = py.detach(|| {
            let bytes = verify_compact_jws(token, &self.keys, &[self.algorithm])?;
            let claims = validate_route_claims(
                &bytes,
                ClaimMode::Access,
                Some(&self.audience),
                Some(&self.issuer),
                0,
                None,
            )?;
            claims.sub.filter(|sub| !sub.is_empty())?;
            Some(bytes)
        })?;
        Some(PyBytes::new(py, &bytes))
    }
}

/// Token inspection also accepts refresh tokens. Only routes enforce token type.
#[pyfunction]
#[pyo3(signature = (token, secret, algorithm, audience, issuer, verify_exp, verify_nbf))]
#[allow(clippy::too_many_arguments)]
pub fn decode_jwt<'py>(
    py: Python<'py>,
    token: &str,
    secret: &[u8],
    algorithm: &str,
    audience: Option<&str>,
    issuer: Option<&str>,
    verify_exp: bool,
    verify_nbf: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let bytes = py
        .detach(|| {
            let alg = parse_jwt_algorithm(algorithm)?;
            // Token inspection accepts EC and Ed25519 private keys. Routes still require a public key.
            let key = match decoding_key(secret, alg.family()) {
                Err(_) if matches!(alg.family(), AlgorithmFamily::Ec | AlgorithmFamily::Ed) => {
                    verification_key_from_private(secret, alg)?
                }
                other => other?,
            };
            let keys = JwtKeySource::Static(StaticKey { key, hmac: None });
            let bytes = verify_compact_jws(token, &keys, &[alg])
                .ok_or("Invalid JWT header or signature")?;
            let claims = parse_claims(&bytes, ClaimMode::Inspection)
                .map_err(|e| format!("Invalid JWT claims: {e}"))?;
            validate_registered_claims(&claims, audience, issuer, 0, verify_exp, verify_nbf)?;
            Ok::<_, String>(bytes)
        })
        .map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &bytes))
}
