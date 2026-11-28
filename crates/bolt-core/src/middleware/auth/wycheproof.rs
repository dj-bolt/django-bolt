//! Wycheproof JWS test vectors against the JWS verification of Bolt.
//!
//! The vectors come from Project Wycheproof (Apache-2.0). See
//! `tests/vectors/wycheproof/README.md` for the source and the version.
//!
//! The test calls [`verify_compact_jws`]: the header, allowlist, key and
//! signature checks of [`decode_and_validate`]. The vectors sign arbitrary
//! payloads, not JWT claim sets, so the claim checks (`exp`, `typ`, `aud`,
//! `iss`) cannot apply. Bolt has no setting that turns them off.

use super::*;
use std::collections::BTreeMap;

const VECTORS: &str =
    include_str!("../../../tests/vectors/wycheproof/json_web_signature_test.json");

/// The vectors where Bolt does not give the result that Wycheproof expects.
/// The test fails when this list and the observed deviations differ.
const EXPECTED_DEVIATIONS: &[(u32, &str)] = &[
    // The vector does not apply. The JWK says "alg": "PS256", but the token
    // (RFC 7520, figure 20) uses PS384. The allowlist has only PS256, so Bolt
    // rejects. With PS384 in the allowlist, Bolt accepts the token.
    (346, "JWK alg PS256, token alg PS384: the allowlist rejects"),
    (350, "JWK alg PS256, token alg PS384: the allowlist rejects"),
    // Bolt gap. build_jwks_key_source skips a key whose "use" is not "sig",
    // but it does not read "key_ops". A key with only "encrypt" verifies.
    (
        355,
        "JWKS key with key_ops [\"encrypt\"] verifies an RS256 token",
    ),
    (
        356,
        "JWKS key with key_ops [\"encrypt\"] verifies an ES256 token",
    ),
    // The vector does not apply. Its token is the same string as the valid
    // token of tcId 357, so it has no padding to reject.
    (367, "token is the same as valid tcId 357"),
    (370, "token is the same as valid tcId 357"),
    // The vector does not apply. A '?' is not base64url, and the signing
    // input is the ASCII of the token as received (RFC 7515, section 5.2).
    // The MAC is for the token without the '?', so it cannot verify.
    (
        372,
        "'?' in the header segment: Bolt rejects, as RFC 7515 asks",
    ),
    (
        373,
        "'?' in the payload segment: Bolt rejects, as RFC 7515 asks",
    ),
];

#[derive(Deserialize)]
struct VectorFile {
    #[serde(rename = "numberOfTests")]
    number_of_tests: usize,
    #[serde(rename = "testGroups")]
    test_groups: Vec<TestGroup>,
}

#[derive(Deserialize)]
struct TestGroup {
    comment: String,
    /// The public JWK. HMAC groups have no public key.
    public: Option<serde_json::Value>,
    private: serde_json::Value,
    tests: Vec<TestCase>,
}

#[derive(Deserialize)]
struct TestCase {
    #[serde(rename = "tcId")]
    tc_id: u32,
    comment: String,
    jws: String,
    result: String,
    flags: Vec<String>,
}

/// The algorithm that the group key is for: its `alg`. A key with no `alg`
/// (the keys for encryption) gets the algorithm of its family that the
/// tokens of the group name.
fn group_algorithm(jwk: &serde_json::Value) -> String {
    if let Some(alg) = jwk["alg"].as_str() {
        return alg.to_string();
    }
    match jwk["kty"].as_str() {
        Some("RSA") => "RS256".to_string(),
        Some("EC") => "ES256".to_string(),
        other => panic!("no algorithm for a key of type {other:?}"),
    }
}

/// Build the key as Bolt builds it from configuration.
///
/// - HMAC: the `k` bytes as the secret, through `build_jwt_decoding_key`
///   when they are UTF-8 (Bolt configuration takes a string), else through
///   the same `DecodingKey::from_secret` call that it makes.
/// - RSA and EC: the public JWK in a one-key JWKS document, through
///   `build_jwks_key_source`. Bolt reads a JWK only in a JWKS.
///
/// An error means that Bolt refuses the configuration, so no token of the
/// group can authenticate.
fn bolt_key(group: &TestGroup, alg: Algorithm) -> Result<JwtKeySource, String> {
    if alg.family() == AlgorithmFamily::Hmac {
        let k = group.private["k"].as_str().expect("an HMAC key has k");
        let secret = URL_SAFE_NO_PAD.decode(k).expect("k is base64url");
        let key = match std::str::from_utf8(&secret) {
            Ok(text) => build_jwt_decoding_key(text, &[alg])?,
            Err(_) => DecodingKey::from_secret(&secret),
        };
        return Ok(JwtKeySource::Static(StaticKey::new(key)));
    }
    let public = group.public.as_ref().expect("an asymmetric key has public");
    build_jwks_key_source(&serde_json::json!({ "keys": [public] }).to_string())
}

#[derive(Default)]
struct Summary {
    passed: usize,
    acceptable: Vec<(u32, bool)>,
    rejected_by_configuration: usize,
    skipped_json_serialization: Vec<u32>,
    skipped_by_algorithm: BTreeMap<String, usize>,
    deviations: Vec<(u32, String)>,
}

#[test]
fn wycheproof_json_web_signature_vectors() {
    let file: VectorFile = serde_json::from_str(VECTORS).expect("the vector file parses");
    let mut summary = Summary::default();
    let mut seen = 0;

    for group in &file.test_groups {
        let jwk = group.public.as_ref().unwrap_or(&group.private);
        let alg_name = group_algorithm(jwk);
        seen += group.tests.len();
        let Ok(alg) = parse_jwt_algorithm(&alg_name) else {
            *summary.skipped_by_algorithm.entry(alg_name).or_default() += group.tests.len();
            continue;
        };
        let keys = bolt_key(group, alg);
        let algorithms = [alg];

        for case in &group.tests {
            // A bearer token is always in compact serialization.
            if case.flags.iter().any(|flag| flag == "JsonSerialization") {
                summary.skipped_json_serialization.push(case.tc_id);
                continue;
            }
            let accepted = match &keys {
                Ok(keys) => verify_compact_jws(&case.jws, keys, &algorithms).is_some(),
                Err(_) => {
                    summary.rejected_by_configuration += 1;
                    false
                }
            };
            let expected = match case.result.as_str() {
                "valid" => true,
                "invalid" => false,
                "acceptable" => {
                    summary.acceptable.push((case.tc_id, accepted));
                    continue;
                }
                other => panic!("tcId {}: unknown result {other:?}", case.tc_id),
            };
            if accepted == expected {
                summary.passed += 1;
            } else {
                summary.deviations.push((
                    case.tc_id,
                    format!(
                        "group {:?} ({alg_name}), test {:?} {:?}: Wycheproof expects {}, Bolt {}",
                        group.comment,
                        case.comment,
                        case.flags,
                        case.result,
                        if accepted { "accepts" } else { "rejects" },
                    ),
                ));
            }
        }
    }

    println!("Wycheproof JWS vectors: {seen} of {}", file.number_of_tests);
    println!("  passed: {}", summary.passed);
    println!(
        "  of these, rejected because Bolt refuses the key configuration: {}",
        summary.rejected_by_configuration
    );
    println!(
        "  skipped, JWS JSON serialization (not a bearer token): {:?}",
        summary.skipped_json_serialization
    );
    println!(
        "  skipped, algorithm that Bolt does not support: {:?}",
        summary.skipped_by_algorithm
    );
    println!(
        "  acceptable, recorded only (tcId, accepted): {:?}",
        summary.acceptable
    );
    println!("  deviations: {}", summary.deviations.len());
    for (tc_id, detail) in &summary.deviations {
        println!("    tcId {tc_id}: {detail}");
    }

    assert_eq!(seen, file.number_of_tests, "every vector is counted");
    let observed: Vec<u32> = summary.deviations.iter().map(|(id, _)| *id).collect();
    let expected: Vec<u32> = EXPECTED_DEVIATIONS.iter().map(|(id, _)| *id).collect();
    assert_eq!(
        observed, expected,
        "the deviations differ from EXPECTED_DEVIATIONS; see the output above"
    );
}
