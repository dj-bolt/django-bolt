/// Pre-allocated error responses for common HTTP status codes
///
/// Inspired by Bun/uWebSockets zero-copy patterns, these responses are
/// stored as static byte slices to eliminate allocations in hot paths.
use crate::error::{ErrorInfo, with_error_info};
use crate::permissions::GuardDenial;
use actix_web::HttpResponse;
use actix_web::http::StatusCode;
use actix_web::http::header::{HeaderValue, WWW_AUTHENTICATE};
use bytes::Bytes;
use std::borrow::Cow;

/// Pre-allocated JSON error bodies for common status codes
/// These are &'static [u8] to avoid any runtime allocations
/// The bodies are stored as static byte slices, eliminating allocation in hot paths
pub static ERROR_BODY_401: &[u8] = br#"{"detail":"Authentication required"}"#;
pub static ERROR_BODY_403: &[u8] = br#"{"detail":"Permission denied"}"#;
pub static ERROR_BODY_404: &[u8] = br#"{"detail":"Not Found"}"#;
pub static ERROR_BODY_405: &[u8] = br#"{"detail":"Method Not Allowed"}"#;
pub static ERROR_BODY_501: &[u8] = br#"{"detail":"Not Implemented"}"#;
pub static ERROR_BODY_400_HOST: &[u8] = br#"{"detail":"Invalid Host header"}"#;
pub static ERROR_BODY_400_TARGET: &[u8] = br#"{"detail":"Invalid request target"}"#;
pub static ERROR_BODY_400_HEADERS: &[u8] = br#"{"detail":"Too many headers"}"#;
pub static ERROR_BODY_413: &[u8] = br#"{"detail":"Payload too large"}"#;

/// The rate limit error body for a `retry_after` of one second.
static RATE_LIMIT_BODY_1: &[u8] =
    br#"{"detail":"Rate limit exceeded. Try again in 1 seconds.","retry_after":1}"#;

/// The rate limit error body for `retry_after` seconds.
///
/// A rejected request waits at most one request interval. At one request per
/// second or more, that is one second, so the common body is static.
pub fn get_rate_limit_body(retry_after: u64) -> Bytes {
    if retry_after == 1 {
        return Bytes::from_static(RATE_LIMIT_BODY_1);
    }
    format!(
        r#"{{"detail":"Rate limit exceeded. Try again in {} seconds.","retry_after":{}}}"#,
        retry_after, retry_after
    )
    .into()
}

/// The status of a final response, or None for a code that cannot be one.
///
/// RFC 9110 section 15: a final status is from 200 to 599. A 1xx status is
/// interim, and no status from 600 has a meaning.
#[inline]
pub fn final_status(code: u16) -> Option<StatusCode> {
    if (200..600).contains(&code) {
        StatusCode::from_u16(code).ok()
    } else {
        None
    }
}

/// Create error responses using static bodies
/// These functions build HttpResponse objects from pre-allocated static byte slices
/// The benefit: no heap allocation for the response body
/// The challenge of a 401 for a route with no auth backend.
static DEFAULT_CHALLENGE: HeaderValue = HeaderValue::from_static("Bearer");

#[inline]
pub fn error_401() -> HttpResponse {
    error_401_challenge(None)
}

/// A 401 with the `WWW-Authenticate` value of the route.
///
/// RFC 9110 section 15.5.2: a 401 carries a challenge that applies to the
/// resource. Python builds the value one time from the auth backends of the
/// route. No error attribute is included (the failure reason is deliberately
/// not disclosed to clients).
#[inline]
pub fn error_401_challenge(challenge: Option<&HeaderValue>) -> HttpResponse {
    let response = HttpResponse::Unauthorized()
        .content_type("application/json")
        .insert_header((
            WWW_AUTHENTICATE,
            challenge.unwrap_or(&DEFAULT_CHALLENGE).clone(),
        ))
        .body(ERROR_BODY_401);
    with_error_info(response, || {
        ErrorInfo::core("not_authenticated", "Authentication required")
    })
}

/// Give a 401 from Python the `WWW-Authenticate` value of the route.
///
/// A challenge that the response has already stays as it is.
#[inline]
pub fn add_challenge(response: &mut HttpResponse, challenge: Option<&HeaderValue>) {
    if response.status() == StatusCode::UNAUTHORIZED
        && let Some(challenge) = challenge
        && !response.headers().contains_key(WWW_AUTHENTICATE)
    {
        response
            .headers_mut()
            .insert(WWW_AUTHENTICATE, challenge.clone());
    }
}

#[inline]
pub fn error_403() -> HttpResponse {
    let response = HttpResponse::Forbidden()
        .content_type("application/json")
        .body(ERROR_BODY_403);
    with_error_info(response, || {
        ErrorInfo::core("forbidden", "Permission denied")
    })
}

/// A 403 carrying a guard's custom `detail`, falling back to the static body.
///
/// The custom body was serialized at registration, so this clones a `Bytes`
/// handle rather than formatting anything.
#[inline]
pub fn error_403_denial(denial: Option<&GuardDenial>) -> HttpResponse {
    match denial {
        None => error_403(),
        Some(denial) => {
            let response = HttpResponse::Forbidden()
                .content_type("application/json")
                .body(denial.body.clone());
            with_error_info(response, || {
                ErrorInfo::core("forbidden", denial.text.clone())
            })
        }
    }
}

#[inline]
pub fn error_404() -> HttpResponse {
    let response = HttpResponse::NotFound()
        .content_type("application/json")
        .body(ERROR_BODY_404);
    with_error_info(response, || ErrorInfo::core("not_found", "Not Found"))
}

/// A 405 for a path that has routes, but none for the method of the request.
///
/// RFC 9110 section 15.5.6: the `Allow` header lists the methods of the path.
pub fn error_405(allowed_methods: &[String]) -> HttpResponse {
    let response = HttpResponse::MethodNotAllowed()
        .content_type("application/json")
        .insert_header(("Allow", allowed_methods.join(", ")))
        .body(ERROR_BODY_405);
    with_error_info(response, || {
        ErrorInfo::core("method_not_allowed", "Method Not Allowed")
    })
}

/// A 501 for a method that Bolt cannot route on any path.
///
/// RFC 9110 section 15.6.2: a server that does not know the method answers 501.
pub fn error_501() -> HttpResponse {
    let response = HttpResponse::NotImplemented()
        .content_type("application/json")
        .body(ERROR_BODY_501);
    with_error_info(response, || {
        ErrorInfo::core("not_implemented", "Not Implemented")
    })
}

/// A 400 for a `Host` value that is not `uri-host [ ":" port ]`.
///
/// RFC 9112, section 3.2: a server must answer 400 to an invalid `Host`.
pub fn error_400_invalid_host() -> HttpResponse {
    let response = HttpResponse::BadRequest()
        .content_type("application/json")
        .body(ERROR_BODY_400_HOST);
    with_error_info(response, || {
        ErrorInfo::core("invalid_host", "Invalid Host header")
    })
}

/// A 400 for an absolute-form target with an authority that is not valid or
/// that names another host or port than `Host`.
///
/// RFC 9112, section 3.2.2: such a target has a host of its own. Bolt does not
/// serve a request that names two hosts.
pub fn error_400_invalid_target() -> HttpResponse {
    let response = HttpResponse::BadRequest()
        .content_type("application/json")
        .body(ERROR_BODY_400_TARGET);
    with_error_info(response, || {
        ErrorInfo::core("invalid_target", "Invalid request target")
    })
}

#[inline]
pub fn error_400_too_many_headers() -> HttpResponse {
    let response = HttpResponse::BadRequest()
        .content_type("application/json")
        .body(ERROR_BODY_400_HEADERS);
    with_error_info(response, || {
        ErrorInfo::core("bad_request", "Too many headers")
    })
}

/// 413 Payload Too Large with static body
#[inline]
pub fn error_413() -> HttpResponse {
    let response = HttpResponse::PayloadTooLarge()
        .content_type("application/json")
        .body(ERROR_BODY_413);
    with_error_info(response, || {
        ErrorInfo::core("payload_too_large", "Payload too large")
    })
}

/// For errors that need dynamic content, we provide a fast formatter
#[inline]
pub fn error_400_header_too_large(max_size: usize) -> HttpResponse {
    let detail = format!("Header value too large (max {} bytes)", max_size);
    let mut body = Vec::with_capacity(16 + detail.len());
    body.extend_from_slice(br#"{"detail":""#);
    body.extend_from_slice(detail.as_bytes());
    body.extend_from_slice(br#""}"#);

    let response = HttpResponse::BadRequest()
        .content_type("application/json")
        .body(body);
    with_error_info(response, || ErrorInfo::core("bad_request", detail))
}

/// The location source of a request value, from the label of its 422 detail.
fn loc_source(label: &str) -> &str {
    match label {
        "Path parameter" => "path",
        "Query parameter" => "query",
        "Header" => "header",
        "Cookie" => "cookie",
        other => other,
    }
}

/// 422 Unprocessable Entity for a path, query, header or cookie value that
/// fails type validation in Rust.
///
/// The body is `{"detail": "<label> '<name>': <msg>"}`. The error formatter
/// gets the field error with the location `[<source>, <name>]`.
#[inline]
pub fn error_422_param(label: &str, name: &str, msg: &str) -> HttpResponse {
    let detail = format!("{} '{}': {}", label, name, msg);
    let mut body = Vec::with_capacity(32 + detail.len());
    body.extend_from_slice(br#"{"detail":"#);
    // The detail echoes client input. serde_json escapes quotes, backslashes,
    // and all control characters, so the body is always valid JSON.
    // It copies the unescaped runs as blocks, which is faster than a byte loop.
    serde_json::to_writer(&mut body, &detail).expect("a write to a Vec cannot fail");
    body.push(b'}');

    let response = HttpResponse::UnprocessableEntity()
        .content_type("application/json")
        .body(body);
    with_error_info(response, || {
        validation_info(serde_json::json!([{
            "loc": [loc_source(label), name],
            "msg": msg,
            "type": "validation_error",
        }]))
    })
}

/// The error information of a 422 with the field errors `errors`.
pub fn validation_info(errors: serde_json::Value) -> ErrorInfo {
    ErrorInfo::Core {
        kind: "validation",
        detail: Cow::Borrowed("Request validation failed"),
        errors: Some(errors),
        extra: None,
        reason: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_error_bodies_valid_json() {
        // Ensure all error bodies are valid JSON
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_401).is_ok());
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_403).is_ok());
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_404).is_ok());
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_400_HEADERS).is_ok());
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_413).is_ok());
    }

    #[test]
    fn a_final_status_is_from_200_to_599() {
        for code in [200, 201, 204, 304, 404, 418, 500, 599] {
            assert_eq!(final_status(code).map(|status| status.as_u16()), Some(code));
        }
        for code in [0, 99, 100, 101, 199, 600, 700, 999, 1000, u16::MAX] {
            assert_eq!(final_status(code), None, "{code}");
        }
    }

    #[test]
    fn test_error_413_static() {
        let response = error_413();
        assert_eq!(
            response.status(),
            actix_web::http::StatusCode::PAYLOAD_TOO_LARGE
        );
    }

    #[test]
    fn error_405_lists_the_methods_in_allow() {
        use actix_web::body::MessageBody;

        crate::error::enable_error_info();
        let response = error_405(&["GET".to_string(), "OPTIONS".to_string()]);
        assert_eq!(
            response.status(),
            actix_web::http::StatusCode::METHOD_NOT_ALLOWED
        );
        assert_eq!(response.headers().get("Allow").unwrap(), "GET, OPTIONS");
        assert_eq!(
            core_info(&response),
            ("method_not_allowed", "Method Not Allowed".to_string(), None)
        );
        let body = response.into_body().try_into_bytes().unwrap();
        assert_eq!(&body[..], ERROR_BODY_405);
        assert!(serde_json::from_slice::<serde_json::Value>(ERROR_BODY_405).is_ok());
    }

    #[test]
    fn test_error_422_param_escapes_to_valid_json() {
        use actix_web::body::MessageBody;

        // Every control character, quotes, backslash, and non-ASCII text.
        let mut detail: String = (0u8..0x20).map(char::from).collect();
        detail.push_str("\"\\ caf\u{e9} \u{1f600}");

        let response = error_422_param("Query parameter", "q", &detail);
        assert_eq!(
            response.status(),
            actix_web::http::StatusCode::UNPROCESSABLE_ENTITY
        );
        let body = response
            .into_body()
            .try_into_bytes()
            .expect("body is bytes");
        let json: serde_json::Value =
            serde_json::from_slice(&body).expect("422 body is valid JSON");
        assert_eq!(json["detail"], format!("Query parameter 'q': {detail}"));
        assert!(body.starts_with(br#"{"detail":"Query parameter 'q': \u0000\u0001"#));
        let short_forms = br#"\t\n\u000b\f\r"#;
        assert!(body.windows(short_forms.len()).any(|w| w == short_forms));
    }

    #[test]
    fn the_rate_limit_body_names_the_wait() {
        // The static body of one second says what the formatted body says.
        for retry_after in [1, 2, 60] {
            let body = get_rate_limit_body(retry_after);
            let json: serde_json::Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(json["retry_after"], retry_after);
            assert_eq!(
                json["detail"],
                format!("Rate limit exceeded. Try again in {retry_after} seconds.")
            );
        }
    }

    fn core_info(response: &HttpResponse) -> (&'static str, String, Option<serde_json::Value>) {
        match response.extensions().get::<ErrorInfo>() {
            Some(ErrorInfo::Core {
                kind,
                detail,
                errors,
                ..
            }) => (kind, detail.to_string(), errors.clone()),
            _ => panic!("the response has no core error info"),
        }
    }

    #[test]
    fn each_error_response_names_its_kind_for_the_formatter() {
        crate::error::enable_error_info();
        let cases = [
            (error_401(), "not_authenticated", "Authentication required"),
            (error_403(), "forbidden", "Permission denied"),
            (error_404(), "not_found", "Not Found"),
            (error_413(), "payload_too_large", "Payload too large"),
            (error_501(), "not_implemented", "Not Implemented"),
            (
                error_400_invalid_host(),
                "invalid_host",
                "Invalid Host header",
            ),
            (
                error_400_invalid_target(),
                "invalid_target",
                "Invalid request target",
            ),
            (
                error_400_too_many_headers(),
                "bad_request",
                "Too many headers",
            ),
            (
                error_400_header_too_large(8192),
                "bad_request",
                "Header value too large (max 8192 bytes)",
            ),
        ];
        for (response, kind, detail) in cases {
            assert_eq!(core_info(&response), (kind, detail.to_string(), None));
        }
    }

    #[test]
    fn a_401_names_the_challenge_of_the_route() {
        let of = |response: &HttpResponse| response.headers().get(WWW_AUTHENTICATE).cloned();
        let route = HeaderValue::from_static("Bearer, ApiKey");
        assert_eq!(of(&error_401_challenge(Some(&route))), Some(route.clone()));
        // A route with no auth backend keeps the Bearer challenge.
        let bearer = Some(HeaderValue::from_static("Bearer"));
        assert_eq!(of(&error_401_challenge(None)), bearer);
        assert_eq!(of(&error_401()), bearer);
    }

    #[test]
    fn add_challenge_changes_only_a_401_with_no_challenge() {
        let of = |response: &HttpResponse| response.headers().get(WWW_AUTHENTICATE).cloned();
        let route = HeaderValue::from_static("ApiKey");

        let mut plain = HttpResponse::Unauthorized().finish();
        add_challenge(&mut plain, Some(&route));
        assert_eq!(of(&plain), Some(route.clone()));

        // The challenge of the handler stays.
        let own = HeaderValue::from_static("Bearer realm=\"api\"");
        let mut with_own = HttpResponse::Unauthorized()
            .insert_header((WWW_AUTHENTICATE, own.clone()))
            .finish();
        add_challenge(&mut with_own, Some(&route));
        assert_eq!(of(&with_own), Some(own));

        // A route with no auth backend has no challenge to add.
        let mut no_backend = HttpResponse::Unauthorized().finish();
        add_challenge(&mut no_backend, None);
        assert_eq!(of(&no_backend), None);

        for status in [
            StatusCode::OK,
            StatusCode::FORBIDDEN,
            StatusCode::PROXY_AUTHENTICATION_REQUIRED,
        ] {
            let mut other = HttpResponse::new(status);
            add_challenge(&mut other, Some(&route));
            assert_eq!(of(&other), None, "{status}");
        }
    }

    #[test]
    fn a_guard_denial_gives_its_own_detail() {
        crate::error::enable_error_info();
        let denial = GuardDenial::new("Client accounts only".to_string());
        let response = error_403_denial(Some(&denial));
        assert_eq!(core_info(&response).1, "Client accounts only");
    }

    #[test]
    fn a_param_error_gives_its_location() {
        crate::error::enable_error_info();
        let response = error_422_param("Header", "x-count", "Invalid integer 'a'");
        let (kind, detail, errors) = core_info(&response);
        assert_eq!(
            (kind, detail.as_str()),
            ("validation", "Request validation failed")
        );
        assert_eq!(
            errors,
            Some(serde_json::json!([{
                "loc": ["header", "x-count"],
                "msg": "Invalid integer 'a'",
                "type": "validation_error",
            }]))
        );
    }

    #[test]
    fn test_error_400_header_size() {
        let response = error_400_header_too_large(8192);
        // Just verify it doesn't panic
        assert_eq!(response.status(), actix_web::http::StatusCode::BAD_REQUEST);
    }
}
