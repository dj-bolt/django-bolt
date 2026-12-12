//! Shared request pipeline logic for production and test handlers.
//!
//! This module contains validation and processing logic that is common
//! between the production handler (handler.rs) and test handler (testing.rs).

// A validator here returns the error response of the request as its `Err`.
// Since actix-web 4.15, `HttpResponse` is larger than the 128-byte limit of
// this lint. A `Box` would make the `Result` smaller, but it would add an
// allocation to each error response. The size costs the success path
// nothing, because a call writes only the `Ok` value.
#![allow(clippy::result_large_err)]

use actix_web::http::Uri;
use actix_web::http::header::HeaderValue;
use actix_web::{HttpRequest, HttpResponse};
use ahash::{AHashMap, AHashSet};
use std::borrow::{Borrow, Cow};
use std::collections::hash_map::Entry;
use std::hash::Hash;

use crate::form_parsing::ValidationError;
use crate::responses;
use crate::router::{PathParams, QueryParams, QuerySentLens, QuerySequences};
use crate::type_coercion::{
    CoercedValue, CoercedValues, TYPE_STRING, TypeHints, coerce_checked_value, coerce_param,
    coerced_value_to_py,
};
use pyo3::prelude::*;
use pyo3::types::PyDict;

/// Empty type-hint map for requests that have no route metadata.
pub static EMPTY_TYPES: std::sync::LazyLock<TypeHints> = std::sync::LazyLock::new(TypeHints::new);

/// Validate and pre-coerce path/query parameters against type hints.
///
/// Each source uses its own type hints, so a query key with the name of a
/// typed path parameter keeps its string. Returns the pre-coerced non-string
/// values of each source. String parameters are validated for length but left as-is.
/// `query` holds the raw query string of `query_params`: the length check counts
/// the bytes of a query value after its percent-decoding.
pub fn validate_and_cache_typed_params<'t>(
    path_params: Option<&PathParams<'_>>,
    query_params: Option<&QueryParams<'_>>,
    query: &mut QuerySentLens<'_>,
    path_types: &'t TypeHints,
    query_types: &'t TypeHints,
    max_length: usize,
) -> Result<(CoercedValues<'t>, CoercedValues<'t>), HttpResponse> {
    let path_coerced = match path_params {
        Some(params) => validate_source(params, path_types, max_length, "Path parameter", None)?,
        None => Vec::new(),
    };
    let query_coerced = match query_params {
        Some(params) => validate_source(
            params,
            query_types,
            max_length,
            "Query parameter",
            Some(query),
        )?,
        None => Vec::new(),
    };
    Ok((path_coerced, query_coerced))
}

/// Validate the values of one request source and pre-coerce its typed values.
///
/// `label` names the source in the 422 detail, for example "Header".
/// The length limit applies to all values, including strings. `types` holds
/// the non-string type hints, keyed by the name in `values`. The result holds
/// only the coerced values. An empty result does not allocate.
///
/// The loop walks the smaller side: a request has many headers but a route
/// types few of them, while path and query maps are usually small.
///
/// The names in the result borrow from `types`, the route metadata, not from
/// `values`. The caller can thus move the request map while it holds the result.
///
/// `values` can own its strings (headers, cookies) or borrow them (query).
pub fn validate_and_cache_source<'t, K, V>(
    values: &AHashMap<K, V>,
    types: &'t TypeHints,
    max_length: usize,
    label: &str,
) -> Result<CoercedValues<'t>, HttpResponse>
where
    K: Borrow<str> + Eq + Hash,
    V: AsRef<str>,
{
    validate_source(values, types, max_length, label, None)
}

/// `validate_and_cache_source`, with the raw query string when `values` holds its params.
fn validate_source<'t, K, V>(
    values: &AHashMap<K, V>,
    types: &'t TypeHints,
    max_length: usize,
    label: &str,
    mut query: Option<&mut QuerySentLens<'_>>,
) -> Result<CoercedValues<'t>, HttpResponse>
where
    K: Borrow<str> + Eq + Hash,
    V: AsRef<str>,
{
    let mut coerced_values = CoercedValues::new();
    if types.len() < values.len() {
        for (name, value) in values {
            let value = value.as_ref();
            // Security: Always validate length for ALL parameters (including strings)
            if value.len() > max_length {
                check_sent_len(
                    label,
                    name.borrow(),
                    value,
                    max_length,
                    query.as_deref_mut(),
                )?;
            }
        }
        for (name, &type_hint) in types {
            if let Some(value) = values.get(name.as_str()) {
                coerce_into(&mut coerced_values, name, value.as_ref(), type_hint, label)?;
            }
        }
    } else {
        for (name, value) in values {
            let (name, value): (&str, &str) = (name.borrow(), value.as_ref());
            // Security: Always validate length for ALL parameters (including strings)
            if value.len() > max_length {
                check_sent_len(label, name, value, max_length, query.as_deref_mut())?;
            }
            if let Some((typed_name, &type_hint)) = types.get_key_value(name) {
                coerce_into(&mut coerced_values, typed_name, value, type_hint, label)?;
            }
        }
    }
    Ok(coerced_values)
}

/// The values of each sequence query key of a route, in the order of the query.
///
/// A route with no sequence keys, or a request with no query, gives an empty
/// result that does not allocate. The length limit applies to each value: the
/// scalar parser keeps the last value of a key, so it does not check the others.
/// The error is the rejected parameter, for HTTP and WebSocket.
pub fn query_sequences<'a>(
    query: &mut QuerySentLens<'a>,
    keys: &AHashSet<String>,
) -> Result<QuerySequences<'a>, ParamError> {
    let (text, max_length) = (query.query(), query.max_length());
    if keys.is_empty() || text.is_empty() {
        return Ok(Vec::new());
    }
    let sequences = crate::router::collect_query_sequences(text, keys);
    for (name, values) in &sequences {
        // Only a long text needs the count of its decoded bytes.
        if values.iter().any(|value| value.len() > max_length)
            && let Some(len) = query.first_over(name)
        {
            return Err(ParamError {
                label: "Query parameter",
                name: name.to_string(),
                msg: too_long_msg(len, max_length),
            });
        }
    }
    Ok(sequences)
}

/// Put each sequence query key in the Python query dict as a list of its values.
pub fn set_query_sequences(
    py: Python<'_>,
    query_dict: &Bound<'_, PyDict>,
    sequences: &[(Cow<'_, str>, Vec<Cow<'_, str>>)],
) -> PyResult<()> {
    for (name, values) in sequences {
        query_dict.set_item(name, pyo3::types::PyList::new(py, values)?)?;
    }
    Ok(())
}

/// A request value that fails validation: its source label, its name and the reason.
#[derive(Debug)]
pub struct ParamError {
    pub label: &'static str,
    pub name: String,
    pub msg: String,
}

impl ParamError {
    /// The 422 response for this error.
    #[cold]
    pub fn into_response(self) -> HttpResponse {
        responses::error_422_param(self.label, &self.name, &self.msg)
    }
}

/// The detail text, for example "Query parameter 'tag': Parameter too long: ...".
impl std::fmt::Display for ParamError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} '{}': {}", self.label, self.name, self.msg)
    }
}

impl From<ParamError> for PyErr {
    fn from(error: ParamError) -> Self {
        pyo3::exceptions::PyValueError::new_err(error.to_string())
    }
}

#[cold]
fn too_long(label: &str, name: &str, len: usize, max_length: usize) -> HttpResponse {
    responses::error_422_param(label, name, &too_long_msg(len, max_length))
}

/// Reject a value whose text is over the limit, unless its bytes as sent fit in it.
#[cold]
fn check_sent_len(
    label: &str,
    name: &str,
    value: &str,
    max_length: usize,
    query: Option<&mut QuerySentLens<'_>>,
) -> Result<(), HttpResponse> {
    let len = sent_len(query, name, value);
    if len > max_length {
        Err(too_long(label, name, len, max_length))
    } else {
        Ok(())
    }
}

/// The byte count of `value` as the client sent it.
///
/// A query value counts its bytes after the percent-decoding. Its text can be
/// longer, because a byte that is not UTF-8 becomes U+FFFD, which has three
/// bytes. The query map holds the last value of a repeated key. Another
/// source gives its text with no such change.
#[cold]
fn sent_len(query: Option<&mut QuerySentLens<'_>>, name: &str, value: &str) -> usize {
    query
        .and_then(|query| query.last(name))
        .unwrap_or(value.len())
}

#[cold]
fn too_long_detail(label: &str, name: &str, len: usize, max_length: usize) -> String {
    format!("{} '{}': {}", label, name, too_long_msg(len, max_length))
}

#[cold]
fn too_long_msg(len: usize, max_length: usize) -> String {
    format!(
        "Parameter too long: {} bytes (max {} bytes)",
        len, max_length
    )
}

#[inline]
fn coerce_into<'t>(
    coerced_values: &mut CoercedValues<'t>,
    name: &'t str,
    value: &str,
    type_hint: u8,
    label: &str,
) -> Result<(), HttpResponse> {
    if type_hint == TYPE_STRING {
        return Ok(());
    }
    // The caller checked the length of each value.
    match coerce_checked_value(Cow::Borrowed(value), type_hint) {
        Ok(coerced) => {
            coerced_values.push((name, coerced));
            Ok(())
        }
        Err(error) => Err(responses::error_422_param(label, name, &error.to_string())),
    }
}

/// Coerce one value when `types` gives it a non-string type hint.
///
/// Returns `Ok(None)` for a value with no type hint or a string type hint.
/// The error is the 422 detail text, prefixed with `label` and `name`.
#[inline]
pub fn coerce_declared_value(
    name: &str,
    value: &str,
    types: &TypeHints,
    max_length: usize,
    label: &str,
) -> Result<Option<CoercedValue>, String> {
    match types.get(name) {
        Some(&type_hint) if type_hint != TYPE_STRING => coerce_param(value, type_hint, max_length)
            .map(Some)
            .map_err(|error| format!("{} '{}': {}", label, name, error)),
        _ => Ok(None),
    }
}

/// Coerce one path or query value as `types` declares, and check its length.
///
/// Unlike [`coerce_declared_value`], the length limit applies to all values,
/// including strings. `query` holds the raw query string of a query value, as
/// in [`validate_and_cache_typed_params`]. The error is the detail text.
#[inline]
pub fn coerce_param_value(
    name: &str,
    value: &str,
    types: &TypeHints,
    max_length: usize,
    label: &str,
    query: Option<&mut QuerySentLens<'_>>,
) -> Result<Option<CoercedValue>, String> {
    if value.len() > max_length {
        let len = sent_len(query, name, value);
        if len > max_length {
            return Err(too_long_detail(label, name, len, max_length));
        }
    }
    match types.get(name) {
        Some(&type_hint) if type_hint != TYPE_STRING => {
            coerce_checked_value(Cow::Borrowed(value), type_hint)
                .map(Some)
                .map_err(|error| format!("{} '{}': {}", label, name, error))
        }
        _ => Ok(None),
    }
}

/// Set `name` in a WebSocket scope dict, coerced when `types` declares it.
///
/// A bad typed value is a `ValueError`, which rejects the upgrade. Values with
/// no type hint stay strings and get no length check, as before.
pub fn set_declared_item(
    py: Python<'_>,
    dict: &Bound<'_, PyDict>,
    name: &str,
    value: &str,
    types: &TypeHints,
    max_length: usize,
    label: &str,
) -> PyResult<()> {
    let coerced = coerce_declared_value(name, value, types, max_length, label);
    set_coerced_item(py, dict, name, value, coerced)
}

/// Set a path `name` in a WebSocket scope dict, coerced when `types` declares it.
///
/// A value that is too long or a bad typed value is a `ValueError`.
/// The error rejects the upgrade, as a header or cookie error does.
pub fn set_param_item(
    py: Python<'_>,
    dict: &Bound<'_, PyDict>,
    name: &str,
    value: &str,
    types: &TypeHints,
    max_length: usize,
    label: &str,
) -> PyResult<()> {
    let coerced = coerce_param_value(name, value, types, max_length, label, None);
    set_coerced_item(py, dict, name, value, coerced)
}

/// Set a query `name` in a WebSocket scope dict, as `set_param_item` does.
/// `query` holds the raw query string of `value` and the length limit.
pub fn set_query_item(
    py: Python<'_>,
    dict: &Bound<'_, PyDict>,
    name: &str,
    value: &str,
    types: &TypeHints,
    query: &mut QuerySentLens<'_>,
) -> PyResult<()> {
    let max_length = query.max_length();
    let coerced = coerce_param_value(
        name,
        value,
        types,
        max_length,
        "Query parameter",
        Some(query),
    );
    set_coerced_item(py, dict, name, value, coerced)
}

#[inline]
fn set_coerced_item(
    py: Python<'_>,
    dict: &Bound<'_, PyDict>,
    name: &str,
    value: &str,
    coerced: Result<Option<CoercedValue>, String>,
) -> PyResult<()> {
    match coerced {
        Ok(Some(coerced)) => dict.set_item(name, coerced_value_to_py(py, &coerced)?),
        Ok(None) => dict.set_item(name, value),
        Err(detail) => Err(pyo3::exceptions::PyValueError::new_err(detail)),
    }
}

/// Return the text of a header value, or None. It accepts the same values as
/// `HeaderValue::to_str`: visible ASCII and tab. actix-web uses http 0.2.
/// Its `to_str` stops at the first bad byte, so the loop does not vectorize.
/// This loop has no early exit, as in http 1.
#[inline]
pub fn header_str(value: &HeaderValue) -> Option<&str> {
    let bytes = value.as_bytes();
    let mut invalid = false;
    for &byte in bytes {
        invalid |= !((32..127).contains(&byte) || byte == b'\t');
    }
    if invalid {
        return None;
    }
    // SAFETY: each byte is a tab or in 32..127, so the bytes are ASCII, and
    // ASCII is valid UTF-8. A second UTF-8 check cost about 100 instructions
    // for each header of a request.
    Some(unsafe { std::str::from_utf8_unchecked(bytes) })
}

/// Whether `value` is a valid `Host` field value: `uri-host [ ":" port ]`.
///
/// RFC 9110, section 7.2, and RFC 3986, section 3.2.2, give the grammar. A
/// `uri-host` is a bracketed IPv6 address, an `IPvFuture` literal, or a
/// `reg-name` (this includes an IPv4 address). The port has digits only, and
/// it can be empty. Two rules are stricter than RFC 3986:
///
/// - An empty host is not valid. An `http` URI with an empty host is not
///   valid (RFC 9110, section 4.2.1), and Bolt serves `http` URIs only.
/// - A `,` is not valid. RFC 9110, section 5.3, joins two field lines of one
///   name with `,`, so `a, b` is two `Host` lines. No DNS name has a `,`.
///
/// RFC 9112, section 3.2: a server must answer `400` to an invalid `Host`.
pub fn is_valid_host(value: &[u8]) -> bool {
    if let Some(literal) = value.strip_prefix(b"[") {
        let Some(end) = literal.iter().position(|&byte| byte == b']') else {
            return false;
        };
        return is_ip_literal(&literal[..end]) && is_port(&literal[end + 1..]);
    }
    // Most hosts are reg-name bytes up to the end or up to `:`. One pass
    // finds the first other byte. A reg-name has no `:`, so it starts the port.
    let end = value
        .iter()
        .position(|&byte| !REG_NAME[byte as usize])
        .unwrap_or(value.len());
    match value.get(end) {
        None => end > 0,
        Some(b':') => end > 0 && is_port(&value[end..]),
        Some(b'%') => {
            let colon = value
                .iter()
                .position(|&byte| byte == b':')
                .unwrap_or(value.len());
            is_reg_name(&value[..colon]) && is_port(&value[colon..])
        }
        Some(_) => false,
    }
}

/// Whether the request target names the host of the `Host` value.
///
/// RFC 9112, section 3.2.2: an absolute-form target such as
/// `http://a.example/path` has an authority. Django and a mounted app read the
/// host from `Host`, and Bolt routes by the path. Thus a target and a `Host`
/// that name two hosts give two views of one request. Such a request fails.
/// A target with no authority passes. An authority that is not a valid host
/// fails, also one with userinfo (`user@host`). With no `Host` (HTTP/1.0),
/// nothing disagrees, so the request passes. `host` must be a valid host.
pub fn target_names_host(uri: &Uri, host: Option<&[u8]>) -> bool {
    let Some(authority) = uri.authority() else {
        return true;
    };
    let authority = authority.as_str().as_bytes();
    if !is_valid_host(authority) {
        return false;
    }
    host.is_none_or(|host| same_authority(uri.scheme_str().unwrap_or(""), authority, host))
}

/// Whether two valid hosts name the same host and port.
///
/// RFC 3986, section 6.2.3: the host does not change with case, and an empty
/// port or the default port of the scheme is the same as no port. Bolt has no
/// TLS, so the scheme of the target gives the default port: 80 for `http` and
/// 443 for `https`. The ports are compared as text, so `080` is not `80`.
fn same_authority(scheme: &str, target: &[u8], host: &[u8]) -> bool {
    let default_port: &[u8] = match scheme {
        "http" => b"80",
        "https" => b"443",
        _ => b"",
    };
    let (target_host, target_port) = split_host_port(target);
    let (host, port) = split_host_port(host);
    target_host.eq_ignore_ascii_case(host)
        && explicit_port(target_port, default_port) == explicit_port(port, default_port)
}

/// The port, or None when it is empty or the default port.
fn explicit_port<'a>(port: &'a [u8], default_port: &[u8]) -> Option<&'a [u8]> {
    (!port.is_empty() && port != default_port).then_some(port)
}

/// Split a valid host into the host and the digits of the port. The port is
/// empty when the value has none.
fn split_host_port(value: &[u8]) -> (&[u8], &[u8]) {
    let end = if value.first() == Some(&b'[') {
        value
            .iter()
            .position(|&byte| byte == b']')
            .map_or(value.len(), |bracket| bracket + 1)
    } else {
        value
            .iter()
            .position(|&byte| byte == b':')
            .unwrap_or(value.len())
    };
    let (host, rest) = value.split_at(end);
    (host, rest.strip_prefix(b":").unwrap_or(rest))
}

/// Whether `rest` is empty or `:` and digits: the optional port after a host.
#[inline]
fn is_port(rest: &[u8]) -> bool {
    match rest {
        [] => true,
        [b':', digits @ ..] => digits.iter().all(u8::is_ascii_digit),
        _ => false,
    }
}

/// The bytes of a reg-name other than `%`: unreserved and sub-delims of
/// RFC 3986, without `,`.
const REG_NAME: [bool; 256] = {
    let mut table = [false; 256];
    let allowed = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+;=";
    let mut index = 0;
    while index < allowed.len() {
        table[allowed[index] as usize] = true;
        index += 1;
    }
    table
};

/// Whether `host` is a non-empty reg-name: allowed bytes and `%` with two hex digits.
#[inline]
fn is_reg_name(host: &[u8]) -> bool {
    if host.is_empty() {
        return false;
    }
    let mut index = 0;
    while index < host.len() {
        let byte = host[index];
        if byte == b'%' {
            match host.get(index + 1..index + 3) {
                Some([high, low]) if high.is_ascii_hexdigit() && low.is_ascii_hexdigit() => {
                    index += 3;
                    continue;
                }
                _ => return false,
            }
        }
        if !REG_NAME[byte as usize] {
            return false;
        }
        index += 1;
    }
    true
}

/// Whether `literal`, the text in the brackets, is an IPv6 address or an
/// `IPvFuture` literal: `"v" 1*HEXDIG "." 1*( unreserved / sub-delims / ":" )`.
fn is_ip_literal(literal: &[u8]) -> bool {
    if let Some(future) = literal
        .strip_prefix(b"v")
        .or_else(|| literal.strip_prefix(b"V"))
    {
        let Some(dot) = future.iter().position(|&byte| byte == b'.') else {
            return false;
        };
        let (version, rest) = (&future[..dot], &future[dot + 1..]);
        return !version.is_empty()
            && version.iter().all(u8::is_ascii_hexdigit)
            && !rest.is_empty()
            && rest
                .iter()
                .all(|&byte| byte == b':' || byte == b',' || REG_NAME[byte as usize]);
    }
    std::str::from_utf8(literal).is_ok_and(|text| text.parse::<std::net::Ipv6Addr>().is_ok())
}

/// Extract headers from request with validation
/// OPTIMIZATION: HeaderName::as_str() already returns lowercase (http crate canonical form)
/// so we skip the redundant to_ascii_lowercase() call (~50ns saved per header)
/// OPTIMIZATION: #[inline] on hot path - called on every request
#[inline]
pub fn extract_headers(
    req: &HttpRequest,
    max_header_size: usize,
) -> Result<AHashMap<String, String>, HttpResponse> {
    const MAX_HEADERS: usize = 100;
    let mut headers: AHashMap<String, String> = AHashMap::with_capacity(16);
    let mut header_count = 0;

    for (name, value) in req.headers().iter() {
        header_count += 1;
        if header_count > MAX_HEADERS {
            return Err(responses::error_400_too_many_headers());
        }
        if let Some(v) = header_str(value) {
            if v.len() > max_header_size {
                return Err(responses::error_400_header_too_large(max_header_size));
            }
            // HeaderName::as_str() returns lowercase already (http crate stores canonically)
            insert_header_line(&mut headers, name.as_str(), v);
        }
    }
    Ok(headers)
}

/// Validate every header but copy only repeated Cookie lines.
pub fn extract_cookie_header(
    req: &HttpRequest,
    max_header_size: usize,
) -> Result<Option<Cow<'_, str>>, HttpResponse> {
    let mut cookie: Option<Cow<'_, str>> = None;
    for (index, (name, value)) in req.headers().iter().enumerate() {
        if index >= 100 {
            return Err(responses::error_400_too_many_headers());
        }
        if let Some(value) = header_str(value) {
            if value.len() > max_header_size {
                return Err(responses::error_400_header_too_large(max_header_size));
            }
            if name == actix_web::http::header::COOKIE {
                if let Some(joined) = cookie.as_mut() {
                    joined.to_mut().push_str("; ");
                    joined.to_mut().push_str(value);
                } else {
                    cookie = Some(Cow::Borrowed(value));
                }
            }
        }
    }
    Ok(cookie)
}

/// Add one header line to `headers`. `name` must be lowercase.
///
/// Django joins repeated `Cookie` lines with `"; "`, so each line counts.
/// Another repeated header keeps its last line.
#[inline]
pub fn insert_header_line(headers: &mut AHashMap<String, String>, name: &str, value: &str) {
    match headers.entry(name.to_owned()) {
        // The common request: the first line of a name takes the vacant slot.
        // One hash and the same two copies as a plain insert. No join.
        Entry::Vacant(slot) => {
            slot.insert(value.to_owned());
        }
        // Only a second `Cookie` line gets here and grows the joined value.
        Entry::Occupied(mut joined) if name == "cookie" => {
            let joined = joined.get_mut();
            joined.push_str("; ");
            joined.push_str(value);
        }
        Entry::Occupied(mut last) => {
            last.insert(value.to_owned());
        }
    }
}

/// Build HTTP 422 response for validation errors
pub fn build_validation_error_response(error: &ValidationError) -> HttpResponse {
    let body = serde_json::json!({ "detail": [error.to_json()] });
    let response = HttpResponse::UnprocessableEntity()
        .content_type("application/json")
        .body(body.to_string());
    crate::error::with_error_info(response, || {
        responses::validation_info(serde_json::json!([error.to_json()]))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::type_coercion::{TYPE_BOOL, TYPE_INT};
    use actix_web::body::MessageBody;
    use proptest::prelude::*;

    proptest! {
        #[test]
        fn header_str_accepts_what_to_str_accepts(
            bytes in prop::collection::vec(
                prop_oneof![8 => 0x20u8..0x7f, 1 => Just(b'\t'), 1 => 0x80u8..=0xff],
                0..300,
            ),
        ) {
            let value = HeaderValue::from_bytes(&bytes).unwrap();
            prop_assert_eq!(header_str(&value), value.to_str().ok());
        }

        // Random high bytes are almost never valid UTF-8, so the test above
        // seldom gives a value that `from_utf8` accepts. This one sends whole
        // characters, also non-ASCII ones.
        #[test]
        fn header_str_rejects_non_ascii_text(text in "[ -~\t\u{80}-\u{10FFFF}]{0,40}") {
            let value = HeaderValue::from_bytes(text.as_bytes()).unwrap();
            prop_assert_eq!(header_str(&value), value.to_str().ok());
        }
    }

    #[test]
    fn header_str_rejects_utf8_text_that_is_not_ascii() {
        let value = HeaderValue::from_bytes("café".as_bytes()).unwrap();
        assert_eq!(header_str(&value), None);
        let value = HeaderValue::from_static("cafe\tbar");
        assert_eq!(header_str(&value), Some("cafe\tbar"));
    }

    #[test]
    fn query_sequences_checks_the_length_of_each_value() {
        let keys: AHashSet<String> = ["tag".to_string()].into_iter().collect();
        let sequences =
            query_sequences(&mut QuerySentLens::new("tag=abc&tag=de", 3), &keys).unwrap();
        assert_eq!(
            sequences,
            vec![(Cow::from("tag"), vec![Cow::from("abc"), Cow::from("de")])]
        );
        let detail = query_sequences(&mut QuerySentLens::new("tag=abcd&tag=a", 3), &keys)
            .unwrap_err()
            .to_string();
        assert_eq!(
            detail,
            "Query parameter 'tag': Parameter too long: 4 bytes (max 3 bytes)"
        );
        assert!(
            query_sequences(&mut QuerySentLens::new("", 3), &keys)
                .unwrap()
                .is_empty()
        );
        assert!(
            query_sequences(&mut QuerySentLens::new("tag=abcd", 3), &Default::default())
                .unwrap()
                .is_empty()
        );
    }

    /// `%FF` decodes to one byte, and its text U+FFFD has three bytes.
    #[test]
    fn a_query_value_counts_its_bytes_after_the_percent_decoding() {
        let at_limit = format!("v={}", "%FF".repeat(17));
        let over_limit = format!("v=a&v={}", "%FF".repeat(18));
        let message = "Query parameter 'v': Parameter too long: 18 bytes (max 17 bytes)";

        let typed = types(&[("v", TYPE_INT)]);
        let untyped = types(&[]);
        let query = crate::router::parse_query_string(&at_limit);
        let checked = validate_and_cache_typed_params(
            None,
            Some(&query),
            &mut QuerySentLens::new(&at_limit, 17),
            &untyped,
            &untyped,
            17,
        );
        assert!(checked.is_ok());
        let query = crate::router::parse_query_string(&over_limit);
        let response = validate_and_cache_typed_params(
            None,
            Some(&query),
            &mut QuerySentLens::new(&over_limit, 17),
            &untyped,
            &untyped,
            17,
        )
        .unwrap_err();
        assert!(detail(response).contains(message));

        let keys: AHashSet<String> = ["v".to_string()].into_iter().collect();
        assert!(query_sequences(&mut QuerySentLens::new(&at_limit, 17), &keys).is_ok());
        let error = query_sequences(&mut QuerySentLens::new(&over_limit, 17), &keys).unwrap_err();
        assert_eq!(error.to_string(), message);

        let value = "\u{FFFD}".repeat(17);
        let checked = coerce_param_value(
            "v",
            &value,
            &untyped,
            17,
            "Query parameter",
            Some(&mut QuerySentLens::new(&at_limit, 17)),
        );
        assert!(checked.is_ok());
        let value = "\u{FFFD}".repeat(18);
        let error = coerce_param_value(
            "v",
            &value,
            &untyped,
            17,
            "Query parameter",
            Some(&mut QuerySentLens::new(&over_limit, 17)),
        );
        assert_eq!(error.unwrap_err(), message);
        // A typed value is checked first on its bytes, then on its type.
        let error = coerce_param_value(
            "v",
            "\u{FFFD}",
            &typed,
            17,
            "Query parameter",
            Some(&mut QuerySentLens::new("v=%FF", 17)),
        );
        assert!(error.unwrap_err().contains("Invalid integer"));
    }

    fn values(pairs: &[(&str, &str)]) -> AHashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    fn path_values<'a>(pairs: &[(&'a str, &'a str)]) -> PathParams<'a> {
        pairs.iter().map(|(k, v)| (*k, Cow::Borrowed(*v))).collect()
    }

    fn types(pairs: &[(&str, u8)]) -> TypeHints {
        pairs.iter().map(|(k, v)| (k.to_string(), *v)).collect()
    }

    fn detail(response: HttpResponse) -> String {
        assert_eq!(response.status(), 422);
        let bytes = response.into_body().try_into_bytes().unwrap();
        String::from_utf8(bytes.to_vec()).unwrap()
    }

    fn scans() -> usize {
        crate::router::QUERY_SCANS.with(std::cell::Cell::get)
    }

    /// Many values with a text over the limit and bytes under it: one pass for
    /// the request, as HTTP and the WebSocket scope check them.
    #[test]
    fn a_query_with_many_long_texts_is_read_once() {
        let query: String = (0..64)
            .map(|i| format!("k{i}={}", "%FF".repeat(6)))
            .collect::<Vec<_>>()
            .join("&");
        let untyped = types(&[]);
        let keys: AHashSet<String> = (0..64).map(|i| format!("k{i}")).collect();
        let params = crate::router::parse_query_string(&query);

        let before = scans();
        let mut lens = QuerySentLens::new(&query, 17);
        assert_eq!(query_sequences(&mut lens, &keys).unwrap().len(), 64);
        let checked =
            validate_and_cache_typed_params(None, Some(&params), &mut lens, &untyped, &untyped, 17);
        assert!(checked.is_ok());
        assert_eq!(scans() - before, 1);

        let before = scans();
        let mut lens = QuerySentLens::new(&query, 17);
        for (name, value) in &params {
            let checked = coerce_param_value(
                name,
                value,
                &untyped,
                17,
                "Query parameter",
                Some(&mut lens),
            );
            assert!(checked.is_ok());
        }
        assert!(query_sequences(&mut lens, &keys).is_ok());
        assert_eq!(scans() - before, 1);
    }

    #[test]
    fn a_query_with_no_long_text_is_not_read_again() {
        let query = "a=1&b=%FF&tag=x&tag=y";
        let keys: AHashSet<String> = ["tag".to_string()].into_iter().collect();
        let params = crate::router::parse_query_string(query);
        let untyped = types(&[]);
        let before = scans();
        let mut lens = QuerySentLens::new(query, 17);
        assert!(query_sequences(&mut lens, &keys).is_ok());
        let checked =
            validate_and_cache_typed_params(None, Some(&params), &mut lens, &untyped, &untyped, 17);
        assert!(checked.is_ok());
        assert_eq!(scans(), before);
    }

    #[test]
    fn repeated_cookie_lines_join_as_django_joins_them() {
        let request = actix_web::test::TestRequest::default()
            .append_header(("cookie", "a=1"))
            .append_header(("cookie", "b=2"))
            .append_header(("cookie", "c=3"))
            .append_header(("x-tag", "first"))
            .append_header(("x-tag", "last"))
            .to_http_request();
        let headers = extract_headers(&request, 1024).unwrap();
        assert_eq!(headers["cookie"], "a=1; b=2; c=3");
        // Only `Cookie` lines join. Another repeated header keeps its last line.
        assert_eq!(headers["x-tag"], "last");
    }

    #[test]
    fn source_coerces_only_typed_values() {
        // Fewer types than values: the loop walks the types.
        let headers = values(&[
            ("x-count", "5"),
            ("x-debug", "yes"),
            ("accept", "text/html"),
        ]);
        let hints = types(&[("x-count", TYPE_INT), ("x-debug", TYPE_BOOL)]);
        let mut coerced = validate_and_cache_source(&headers, &hints, 64, "Header").unwrap();
        coerced.sort_by_key(|(name, _)| *name);
        assert_eq!(coerced.len(), 2);
        assert!(matches!(coerced[0], ("x-count", CoercedValue::Int(5))));
        assert!(matches!(coerced[1], ("x-debug", CoercedValue::Bool(true))));
    }

    #[test]
    fn source_walks_values_when_types_are_more() {
        let query = values(&[("page", "2")]);
        let hints = types(&[("page", TYPE_INT), ("limit", TYPE_INT), ("q", TYPE_STRING)]);
        let coerced = validate_and_cache_source(&query, &hints, 64, "Query parameter").unwrap();
        assert!(matches!(coerced[..], [("page", CoercedValue::Int(2))]));
        let bad = values(&[("limit", "x")]);
        let response = validate_and_cache_source(&bad, &hints, 64, "Query parameter").unwrap_err();
        assert!(detail(response).contains("Query parameter 'limit'"));
    }

    #[test]
    fn source_with_no_types_does_not_allocate() {
        let headers = values(&[("accept", "*/*")]);
        let hints = types(&[]);
        let coerced = validate_and_cache_source(&headers, &hints, 64, "Header").unwrap();
        assert!(coerced.is_empty());
        assert_eq!(coerced.capacity(), 0);
    }

    #[test]
    fn source_rejects_invalid_value_with_label_and_name() {
        let headers = values(&[("x-count", "abc")]);
        let hints = types(&[("x-count", TYPE_INT)]);
        let response = validate_and_cache_source(&headers, &hints, 64, "Header").unwrap_err();
        let body = detail(response);
        assert!(body.contains("Header 'x-count'"), "{body}");
        assert!(body.contains("abc"), "{body}");
    }

    #[test]
    fn source_rejects_long_untyped_value_in_both_loop_orders() {
        let long = "a".repeat(65);
        // More values than types: the length loop runs on its own.
        let cookies = values(&[("a", "1"), ("b", "2"), ("session", &long)]);
        let response =
            validate_and_cache_source(&cookies, &types(&[("a", TYPE_INT)]), 64, "Cookie")
                .unwrap_err();
        assert!(detail(response).contains("Cookie 'session': Parameter too long"));
        // No more values than types: the length check runs in the value loop.
        let single = values(&[("session", &long)]);
        let response = validate_and_cache_source(&single, &types(&[("a", TYPE_INT)]), 64, "Cookie")
            .unwrap_err();
        assert!(detail(response).contains("Cookie 'session': Parameter too long"));
    }

    #[test]
    fn declared_value_skips_string_and_unknown_names() {
        let hints = types(&[("x-name", TYPE_STRING)]);
        assert!(
            coerce_declared_value("x-name", "1", &hints, 64, "Header")
                .unwrap()
                .is_none()
        );
        assert!(
            coerce_declared_value("other", "1", &hints, 64, "Header")
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn param_value_rejects_bad_typed_value_with_label_and_name() {
        let hints = types(&[("limit", TYPE_INT)]);
        let detail =
            coerce_param_value("limit", "abc", &hints, 64, "Query parameter", None).unwrap_err();
        assert!(
            detail.starts_with("Query parameter 'limit': Invalid integer 'abc'"),
            "{detail}"
        );
        assert!(matches!(
            coerce_param_value("limit", "7", &hints, 64, "Query parameter", None),
            Ok(Some(CoercedValue::Int(7)))
        ));
        let detail = coerce_param_value(
            "limit",
            &"1".repeat(65),
            &hints,
            64,
            "Query parameter",
            None,
        )
        .unwrap_err();
        assert_eq!(
            detail,
            "Query parameter 'limit': Parameter too long: 65 bytes (max 64 bytes)"
        );
    }

    #[test]
    fn param_value_checks_length_of_untyped_value() {
        let hints = types(&[]);
        assert!(
            coerce_param_value("q", "short", &hints, 64, "Path parameter", None)
                .unwrap()
                .is_none()
        );
        let detail = coerce_param_value("q", &"a".repeat(65), &hints, 64, "Path parameter", None)
            .unwrap_err();
        assert_eq!(
            detail,
            "Path parameter 'q': Parameter too long: 65 bytes (max 64 bytes)"
        );
    }

    #[test]
    fn path_and_query_keep_their_labels() {
        let hints = types(&[("id", TYPE_INT)]);
        let none = types(&[]);
        let bad = path_values(&[("id", "x")]);
        let response = validate_and_cache_typed_params(
            Some(&bad),
            None,
            &mut QuerySentLens::new("", 64),
            &hints,
            &none,
            64,
        )
        .unwrap_err();
        assert!(detail(response).contains("Path parameter 'id'"));
        let bad_query = crate::router::parse_query_string("id=x");
        let response = validate_and_cache_typed_params(
            None,
            Some(&bad_query),
            &mut QuerySentLens::new("id=x", 64),
            &none,
            &hints,
            64,
        )
        .unwrap_err();
        assert!(detail(response).contains("Query parameter 'id'"));
    }

    #[test]
    fn a_query_key_with_the_name_of_a_typed_path_parameter_keeps_its_string() {
        let path_hints = types(&[("id", TYPE_INT)]);
        let query_hints = types(&[]);
        let path = path_values(&[("id", "5")]);
        let query = crate::router::parse_query_string("id=x");
        let (path_coerced, query_coerced) = validate_and_cache_typed_params(
            Some(&path),
            Some(&query),
            &mut QuerySentLens::new("id=x", 64),
            &path_hints,
            &query_hints,
            64,
        )
        .unwrap();
        assert!(matches!(path_coerced[..], [("id", CoercedValue::Int(5))]));
        assert!(query_coerced.is_empty());
    }

    #[test]
    fn source_accepts_a_value_of_max_length_in_both_loop_orders() {
        let max = "a".repeat(64);
        // More values than types.
        let cookies = values(&[("a", "1"), ("session", &max)]);
        assert!(
            validate_and_cache_source(&cookies, &types(&[("a", TYPE_INT)]), 64, "Cookie").is_ok()
        );
        // No more values than types.
        let single = values(&[("session", &max)]);
        assert!(
            validate_and_cache_source(&single, &types(&[("a", TYPE_INT)]), 64, "Cookie").is_ok()
        );
    }

    #[test]
    fn param_value_accepts_an_untyped_value_of_max_length() {
        let value = "a".repeat(64);
        assert!(
            coerce_param_value("q", &value, &types(&[]), 64, "Path parameter", None)
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn a_valid_host_passes() {
        for host in [
            "example.com",
            "example.com:8080",
            "EXAMPLE.com:",
            "localhost",
            "127.0.0.1:8000",
            "my_service:8000",
            "xn--bcher-kva.example",
            "a-b.c~d",
            "%41bc",
            "!$&'()*+;=",
            "[::1]",
            "[::1]:443",
            "[2001:db8::7]:80",
            "[::ffff:192.0.2.1]",
            "[v1.fe:80::1]",
            "1",
        ] {
            assert!(is_valid_host(host.as_bytes()), "{host:?} must pass");
        }
    }

    #[test]
    fn an_invalid_host_fails() {
        for host in [
            "",
            "user@example.com",
            "example.com/path",
            "example.com, other.example",
            "example.com,other.example",
            "example.com:80, other.example",
            "example.com:8o",
            "example.com:80:80",
            "exa mple.com",
            "example.com?x",
            "example.com#x",
            "exa\\mple.com",
            "%4",
            "%zz",
            "[::1",
            "::1",
            "[::1]x",
            "[::1]:8o",
            "[]",
            "[example.com]",
            "[fe80::1%25eth0]",
            "[v.x]",
            "[v1.]",
            ":80",
            "\"example.com\"",
            "<script>",
        ] {
            assert!(!is_valid_host(host.as_bytes()), "{host:?} must fail");
        }
    }

    /// RFC 3986 `uri-host [ ":" port ]` with the two stricter rules of
    /// `is_valid_host`, written as a regular expression.
    fn host_grammar() -> regex::bytes::Regex {
        let unreserved = r"A-Za-z0-9\-._~";
        let sub_delims = r"!$&'()*+;="; // without ","
        let reg_name = format!(r"(?:[{unreserved}{sub_delims}]|%[0-9A-Fa-f]{{2}})+");
        let ip_future = format!(r"[vV][0-9A-Fa-f]+\.[{unreserved}{sub_delims},:]+");
        let ip_literal = format!(r"\[(?:[0-9A-Fa-f:.]+|{ip_future})\]");
        regex::bytes::Regex::new(&format!(r"\A(?:{reg_name}|{ip_literal})(?::[0-9]*)?\z")).unwrap()
    }

    proptest! {
        /// The validator agrees with the grammar. An IPv6 literal must also
        /// parse as an IPv6 address, which the expression cannot say.
        #[test]
        fn is_valid_host_follows_the_grammar(
            value in prop::collection::vec(
                prop_oneof![
                    6 => prop::sample::select(b"az09.-_~%:[]v@/,; !=\"#?\\\t".to_vec()),
                    1 => any::<u8>(),
                ],
                0..24,
            ),
        ) {
            let grammar = host_grammar().is_match(&value);
            let ipv6_ok = match value.iter().position(|&byte| byte == b']') {
                Some(end) if value.first() == Some(&b'[') && !matches!(value.get(1), Some(b'v' | b'V')) => {
                    std::str::from_utf8(&value[1..end])
                        .is_ok_and(|text| text.parse::<std::net::Ipv6Addr>().is_ok())
                }
                _ => true,
            };
            prop_assert_eq!(is_valid_host(&value), grammar && ipv6_ok, "{:?}", String::from_utf8_lossy(&value));
        }

        /// Each valid reg-name with a port passes.
        #[test]
        fn a_reg_name_with_a_port_passes(
            name in "[A-Za-z0-9._~!$&'()*+;=-]{1,40}",
            port in proptest::option::of(0u32..100_000),
        ) {
            let host = match port {
                Some(port) => format!("{name}:{port}"),
                None => name,
            };
            prop_assert!(is_valid_host(host.as_bytes()), "{:?}", host);
        }
    }

    /// Whether the request with this target and `Host` passes the check.
    fn target_passes(target: &str, host: Option<&str>) -> bool {
        target_names_host(&target.parse::<Uri>().unwrap(), host.map(str::as_bytes))
    }

    #[test]
    fn an_absolute_form_target_must_name_the_host_of_host() {
        // No authority: the origin form and the asterisk form.
        assert!(target_passes("/path", Some("a.example")));
        assert!(target_passes("*", Some("a.example")));
        for (target, host) in [
            ("http://a.example/p", "a.example"),
            ("http://A.Example/p", "a.EXAMPLE"),
            ("http://a.example:80/p", "a.example"),
            ("http://a.example/p", "a.example:80"),
            ("http://a.example:/p", "a.example"),
            ("http://a.example/p", "a.example:"),
            ("https://a.example:443/p", "a.example"),
            ("https://a.example/p", "a.example:443"),
            ("http://a.example:8000/p", "a.example:8000"),
            ("http://[::1]:8000/p", "[::1]:8000"),
            ("http://[::1]/p", "[::1]:80"),
        ] {
            assert!(target_passes(target, Some(host)), "{target} {host}");
        }
        for (target, host) in [
            ("http://b.example/p", "a.example"),
            ("http://a.example:8000/p", "a.example"),
            ("http://a.example/p", "a.example:8000"),
            ("http://a.example:443/p", "a.example"),
            ("https://a.example:80/p", "a.example"),
            ("http://a.example:080/p", "a.example:80"),
            ("http://user@a.example/p", "a.example"),
            ("http://[::1]/p", "[::2]"),
            ("http://a.example/p", "a.example.evil"),
        ] {
            assert!(!target_passes(target, Some(host)), "{target} {host}");
        }
        // HTTP/1.0 with no Host: nothing disagrees with a valid target.
        assert!(target_passes("http://a.example/p", None));
        assert!(!target_passes("http://user@a.example/p", None));
    }

    proptest! {
        /// A target passes only when it names the host and port of `Host`:
        /// the same host in any case, and the same port, where an empty port
        /// and the default port of the scheme are no port. A target with
        /// userinfo never passes.
        #[test]
        fn a_target_passes_only_with_the_host_and_port_of_host(
            https in any::<bool>(),
            userinfo in any::<bool>(),
            target in (0usize..3, any::<bool>(), 0usize..6),
            host in (0usize..3, any::<bool>(), 0usize..6),
        ) {
            const NAMES: [&str; 3] = ["a.example", "b.example", "[::1]"];
            const PORTS: [Option<&str>; 6] =
                [None, Some(""), Some("80"), Some("443"), Some("8000"), Some("080")];
            let render = |(name, upper, port): (usize, bool, usize)| {
                let name = if upper { NAMES[name].to_uppercase() } else { NAMES[name].to_owned() };
                PORTS[port].map_or(name.clone(), |port| format!("{name}:{port}"))
            };
            let (scheme, default_port) = if https { ("https", "443") } else { ("http", "80") };
            let port_of = |port: usize| PORTS[port].filter(|p| !p.is_empty() && *p != default_port);
            let same = target.0 == host.0 && port_of(target.2) == port_of(host.2);
            let user = if userinfo { "user@" } else { "" };
            let uri: Uri = format!("{scheme}://{user}{}/p", render(target)).parse().unwrap();
            prop_assert_eq!(
                target_names_host(&uri, Some(render(host).as_bytes())),
                same && !userinfo,
                "{} {}", uri, render(host)
            );
        }
    }

    fn request_with_headers(count: usize) -> HttpRequest {
        (0..count)
            .fold(actix_web::test::TestRequest::default(), |request, i| {
                request.append_header((format!("x-h{i}"), "v"))
            })
            .to_http_request()
    }

    #[test]
    fn a_request_can_have_100_headers_and_not_101() {
        let request = request_with_headers(100);
        assert_eq!(extract_headers(&request, 1024).unwrap().len(), 100);
        assert!(extract_cookie_header(&request, 1024).is_ok());

        let request = request_with_headers(101);
        for response in [
            extract_headers(&request, 1024).unwrap_err(),
            extract_cookie_header(&request, 1024).unwrap_err(),
        ] {
            assert_eq!(response.status(), 400);
            let body = response.into_body().try_into_bytes().unwrap();
            assert_eq!(&body[..], responses::ERROR_BODY_400_HEADERS);
        }
    }

    #[test]
    fn a_header_value_can_have_max_header_size_bytes_and_not_one_more() {
        let max = format!("a={}", "b".repeat(14));
        let request = actix_web::test::TestRequest::default()
            .append_header(("cookie", max.as_str()))
            .append_header(("x-tag", "c".repeat(16)))
            .to_http_request();
        assert_eq!(extract_headers(&request, 16).unwrap()["cookie"], max);
        assert_eq!(
            extract_cookie_header(&request, 16).unwrap().as_deref(),
            Some(max.as_str())
        );

        for over in [("cookie", format!("{max}c")), ("x-tag", "c".repeat(17))] {
            let request = actix_web::test::TestRequest::default()
                .append_header(over)
                .to_http_request();
            assert_eq!(extract_headers(&request, 16).unwrap_err().status(), 400);
            assert_eq!(
                extract_cookie_header(&request, 16).unwrap_err().status(),
                400
            );
        }
    }
    /// The JSON body of a response.
    fn json_body(response: HttpResponse) -> serde_json::Value {
        let bytes = response.into_body().try_into_bytes().unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[test]
    fn a_param_error_gives_a_422_that_names_its_source_and_value() {
        let error = ParamError {
            label: "Query parameter",
            name: "page".to_string(),
            msg: "Expected an integer".to_string(),
        };
        let response = error.into_response();
        assert_eq!(response.status(), 422);
        assert_eq!(
            response.headers().get("content-type").unwrap(),
            "application/json"
        );
        assert_eq!(
            json_body(response),
            serde_json::json!({"detail": "Query parameter 'page': Expected an integer"})
        );
    }

    #[test]
    fn a_validation_error_gives_a_422_with_the_error_in_a_list() {
        let error = ValidationError::file_too_large("upload", 10, 20);
        let response = build_validation_error_response(&error);
        assert_eq!(response.status(), 422);
        assert_eq!(
            response.headers().get("content-type").unwrap(),
            "application/json"
        );
        assert_eq!(
            json_body(response),
            serde_json::json!({"detail": [error.to_json()]})
        );
    }
}
