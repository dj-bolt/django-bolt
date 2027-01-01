//! Sign tokens and inspect their claims from Python.

use jsonwebtoken::{AlgorithmFamily, EncodingKey, Header};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::value::RawValue;

use super::{
    JwtKeySource, StaticKey, decoding_key, parse_jwt_algorithm, parse_token_claims,
    validate_registered_claims, verify_compact_jws,
};

/// A public key must never serve as an HMAC secret.
pub(super) fn check_hmac_secret(secret: &[u8]) -> Result<(), &'static str> {
    if secret.is_empty()
        || secret.windows(11).any(|part| part == b"-----BEGIN ")
        || ["ssh-", "ecdsa-", "sk-ssh-", "sk-ecdsa-"]
            .iter()
            .any(|prefix| secret.trim_ascii_start().starts_with(prefix.as_bytes()))
    {
        return Err("JWT HMAC requires a nonempty shared secret, not a PEM or SSH key");
    }
    Ok(())
}

/// Reuse the header and signing key for both tokens in a pair.
#[pyclass(frozen, module = "django_bolt._core")]
pub struct JwtSigner {
    key: EncodingKey,
    header: Header,
}

#[pymethods]
impl JwtSigner {
    #[new]
    #[pyo3(signature = (secret, algorithm, headers=None))]
    fn new(secret: &[u8], algorithm: &str, headers: Option<&[u8]>) -> PyResult<Self> {
        let alg = parse_jwt_algorithm(algorithm).map_err(PyValueError::new_err)?;
        let header = match headers {
            None => Header::new(alg),
            Some(bytes) => {
                let header: Header = serde_json::from_slice(bytes)
                    .map_err(|e| PyValueError::new_err(format!("Invalid JWT header: {e}")))?;
                if header.alg != alg {
                    return Err(PyValueError::new_err(
                        "JWT header cannot change the signing algorithm",
                    ));
                }
                if header.crit.is_some()
                    || header
                        .extras
                        .inner()
                        .get("b64")
                        .is_some_and(|value| value != true)
                {
                    return Err(PyValueError::new_err("Unsupported JWT header extension"));
                }
                header
            }
        };
        let key = match alg.family() {
            AlgorithmFamily::Hmac => {
                check_hmac_secret(secret).map_err(PyValueError::new_err)?;
                Ok(EncodingKey::from_secret(secret))
            }
            AlgorithmFamily::Rsa => EncodingKey::from_rsa_pem(secret),
            AlgorithmFamily::Ec => EncodingKey::from_ec_pem(secret),
            AlgorithmFamily::Ed => EncodingKey::from_ed_pem(secret),
        }
        .map_err(|e| PyValueError::new_err(format!("Invalid JWT signing key: {e}")))?;
        Ok(Self { key, header })
    }

    fn encode(&self, py: Python<'_>, payload: &[u8]) -> PyResult<String> {
        // Keep the original JSON so large integers retain their precision.
        let claims: &RawValue = serde_json::from_slice(payload)
            .map_err(|e| PyValueError::new_err(format!("Invalid JWT claims: {e}")))?;
        if !claims.get().starts_with('{') {
            return Err(PyValueError::new_err("JWT claims must be an object"));
        }
        py.detach(|| jsonwebtoken::encode(&self.header, &claims, &self.key))
            .map_err(|e| PyValueError::new_err(format!("JWT signing failed: {e}")))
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
    let alg = parse_jwt_algorithm(algorithm).map_err(PyValueError::new_err)?;
    let key = decoding_key(secret, alg.family()).map_err(PyValueError::new_err)?;
    // A single inspection needs only one HMAC algorithm.
    let keys = JwtKeySource::Static(StaticKey { key, hmac: None });
    let bytes = py
        .detach(|| verify_compact_jws(token, &keys, &[alg]))
        .ok_or_else(|| PyValueError::new_err("Invalid JWT header or signature"))?;
    let claims = parse_token_claims(&bytes)
        .map_err(|e| PyValueError::new_err(format!("Invalid JWT claims: {e}")))?;
    validate_registered_claims(&claims, audience, issuer, 0, verify_exp, verify_nbf)
        .map_err(PyValueError::new_err)?;
    // Return the complete payload, including nested claims that routes do not use.
    Ok(PyBytes::new(py, &bytes))
}
