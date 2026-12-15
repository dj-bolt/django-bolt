//! Give the framework error responses to the error formatter of the app.
//!
//! The builders of the error responses put an `ErrorInfo` in the response
//! extensions. When the app sets `BoltAPI(error_formatter=...)`, the handler
//! calls `format_error_response` for each response with a status of 400 or
//! more. A response with no `ErrorInfo` comes from a handler, and stays as it is.
//! This code runs on error paths only.
//!
//! Startup reads one time whether the renderer is a coroutine function
//! (`AppState::error_renderer_awaits`). It is one only for an async formatter
//! that can suspend.

use actix_web::http::StatusCode;
use actix_web::http::header::{CONTENT_LENGTH, CONTENT_TYPE, HeaderName, HeaderValue, SET_COOKIE};
use actix_web::{HttpRequest, HttpResponse};
use ahash::AHashMap;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyTuple};
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use bolt_core::cookies::format_cookie;
use bolt_core::error::ErrorInfo;
use bolt_core::middleware::client_ip;
use bolt_core::request::{PyRequest, client_path};
use bolt_core::request_pipeline::insert_header_line;
use bolt_core::response_meta::{CookieData, RawCookieTuple};
use bolt_core::state::AppState;
use bolt_core::type_coercion::string_map_to_py_dict;

use crate::handler::SKIP_CORS_HEADER_NAME;

/// The result of `format_error_response`.
pub enum Formatted {
    Ready(HttpResponse),
    /// An async formatter gave control to the event loop. The future ends
    /// with the response.
    Pending(Pin<Box<dyn Future<Output = HttpResponse>>>),
}

/// The response of the formatter for a framework error, or `response` itself.
///
/// The formatter does not get `response` when it has no `ErrorInfo`. When the
/// formatter fails, Python logs the failure and the default response goes out.
///
/// An async formatter that can suspend starts as a task of the worker loop,
/// on this thread. A task that ends in its first step gives `Ready`.
#[cold]
#[inline(never)]
pub fn format_error_response(
    mut response: HttpResponse,
    req: &HttpRequest,
    state: &Arc<AppState>,
    handler_id: Option<usize>,
) -> Formatted {
    if !state.error_renderer_awaits {
        return Formatted::Ready(format_without_await(response, req, state, handler_id));
    }
    let Some(renderer) = state.error_renderer.as_ref() else {
        return Formatted::Ready(response);
    };
    let Some(info) = response.extensions_mut().remove::<ErrorInfo>() else {
        return Formatted::Ready(response);
    };
    let started = Python::attach(|py| {
        let args = response_render_args(py, &response, &info, req, state, handler_id)?;
        let mut task = bolt_loop::start(py, renderer.clone_ref(py), args.into_any().unbind())?;
        match task.try_result() {
            Some(result) => formatted_response(result?.into_bound(py)).map(Ok),
            None => Ok(Err(task)),
        }
    });
    match started {
        Ok(Ok(formatted)) => Formatted::Ready(formatted_or_default(Ok(formatted), response)),
        Ok(Err(task)) => Formatted::Pending(Box::pin(async move {
            let result = task.result().await;
            let formatted = Python::attach(|py| formatted_response(result?.into_bound(py)));
            formatted_or_default(formatted, response)
        })),
        Err(err) => Formatted::Ready(formatted_or_default(Err(err), response)),
    }
}

/// `format_error_response` for a renderer that is not a coroutine function.
#[cold]
#[inline(never)]
pub fn format_without_await(
    mut response: HttpResponse,
    req: &HttpRequest,
    state: &Arc<AppState>,
    handler_id: Option<usize>,
) -> HttpResponse {
    let Some(renderer) = state.error_renderer.as_ref() else {
        return response;
    };
    let Some(info) = response.extensions_mut().remove::<ErrorInfo>() else {
        return response;
    };
    let formatted = Python::attach(|py| {
        let args = response_render_args(py, &response, &info, req, state, handler_id)?;
        formatted_response(renderer.bind(py).call1(args)?)
    });
    formatted_or_default(formatted, response)
}

/// `formatted`, or `response` when the formatter gave no response.
fn formatted_or_default(
    formatted: PyResult<Option<HttpResponse>>,
    response: HttpResponse,
) -> HttpResponse {
    match formatted {
        Ok(Some(formatted)) => formatted,
        Ok(None) => response,
        Err(err) => {
            // The Python renderer catches the errors of the formatter, so this
            // is a wrong result. Report it, and send the default response.
            eprintln!("[django-bolt] Warning: error_formatter result is not valid: {err}");
            response
        }
    }
}

/// The response for the `(status, headers, body)` of the renderer. None gives None.
///
/// Python checks the result. A wrong one here sends the default response.
/// The result is a 3-tuple without cookies, or a 4-tuple with them.
fn formatted_response(result: Bound<'_, PyAny>) -> PyResult<Option<HttpResponse>> {
    if result.is_none() {
        return Ok(None);
    }
    let tuple = result.cast::<PyTuple>()?;
    let len = tuple.len();
    if len != 3 && len != 4 {
        return Err(PyValueError::new_err(
            "error_formatter result must be a 3- or 4-tuple",
        ));
    }
    let status: u16 = tuple.get_item(0)?.extract()?;
    let headers: Vec<(String, String)> = tuple.get_item(1)?.extract()?;
    let body: Vec<u8> = tuple.get_item(2)?.extract()?;
    let cookies: Option<Vec<RawCookieTuple>> = if len == 4 {
        tuple.get_item(3)?.extract()?
    } else {
        None
    };
    let status = StatusCode::from_u16(status)
        .ok()
        .filter(|status| {
            status.is_redirection() || status.is_client_error() || status.is_server_error()
        })
        .ok_or_else(|| {
            PyValueError::new_err(format!("status {status} is not a 3xx, 4xx or 5xx"))
        })?;
    let mut builder = HttpResponse::build(status);
    for (name, value) in headers {
        // The helper's CSRF refresh is internal.
        if name.eq_ignore_ascii_case(bolt_core::response_builder::CSRF_REFRESH_HEADER) {
            continue;
        }
        let name =
            HeaderName::try_from(name).map_err(|err| PyValueError::new_err(err.to_string()))?;
        let value =
            HeaderValue::try_from(value).map_err(|err| PyValueError::new_err(err.to_string()))?;
        builder.append_header((name, value));
    }
    for cookie in cookies.unwrap_or_default() {
        if let Some(value) = format_cookie(&CookieData::from_raw_tuple(cookie)) {
            builder.append_header((SET_COOKIE, value));
        }
    }
    // A 304 response has no body (RFC 9110). Drop the formatter bytes, and
    // keep the headers and cookies.
    if status == StatusCode::NOT_MODIFIED {
        return Ok(Some(builder.finish()));
    }
    Ok(Some(builder.body(body)))
}

/// The arguments of the renderer for `response` and its `info`.
fn response_render_args<'py>(
    py: Python<'py>,
    response: &HttpResponse,
    info: &ErrorInfo,
    req: &HttpRequest,
    state: &AppState,
    handler_id: Option<usize>,
) -> PyResult<Bound<'py, PyTuple>> {
    // The skip-CORS marker is internal. The CORS middleware also finds the skip from the route.
    let headers: Vec<(&str, &str)> = response
        .headers()
        .iter()
        .filter(|(name, _)| {
            **name != CONTENT_TYPE && **name != CONTENT_LENGTH && **name != SKIP_CORS_HEADER_NAME
        })
        .filter_map(|(name, value)| Some((name.as_str(), value.to_str().ok()?)))
        .collect();
    render_args(
        py,
        response.status().as_u16(),
        headers,
        info,
        req,
        state,
        handler_id,
    )
}

/// The arguments of `error_handlers.render_core_error`, after the formatter.
pub fn render_args<'py, H>(
    py: Python<'py>,
    status: u16,
    headers: H,
    info: &ErrorInfo,
    req: &HttpRequest,
    state: &AppState,
    handler_id: Option<usize>,
) -> PyResult<Bound<'py, PyTuple>>
where
    H: IntoPyObject<'py>,
{
    let request = Py::new(py, error_request(py, req, state, handler_id)?)?;
    match info {
        ErrorInfo::Core {
            kind,
            detail,
            errors,
            extra,
            reason,
        } => (
            status,
            *kind,
            detail.as_ref(),
            json_bytes(py, errors.as_ref()),
            json_bytes(py, extra.as_ref()),
            headers,
            request,
            py.None(),
            reason.as_deref(),
        )
            .into_pyobject(py),
        ErrorInfo::Exception(exc) => (
            status,
            "",
            "",
            py.None(),
            py.None(),
            headers,
            request,
            exc.clone_ref(py),
            py.None(),
        )
            .into_pyobject(py),
    }
}

fn json_bytes<'py>(
    py: Python<'py>,
    value: Option<&serde_json::Value>,
) -> Option<Bound<'py, PyBytes>> {
    value.map(|value| {
        PyBytes::new(
            py,
            &serde_json::to_vec(value).expect("a JSON value always serializes"),
        )
    })
}

/// The request for the formatter: method, path, query string and headers.
///
/// The Rust core can reject a request before the request object exists, so
/// this builds one.
fn error_request(
    py: Python<'_>,
    req: &HttpRequest,
    state: &AppState,
    handler_id: Option<usize>,
) -> PyResult<PyRequest> {
    let mut headers: AHashMap<String, String> = AHashMap::with_capacity(16);
    for (name, value) in req.headers().iter() {
        if let Ok(value) = value.to_str() {
            insert_header_line(&mut headers, name.as_str(), value);
        }
    }
    let conn_host = headers.get("host").cloned().unwrap_or_default();
    let peer_ip = req.peer_addr().map(|address| address.ip());
    // Same trust rule as a handler request: only a trusted proxy sets the
    // scheme with `X-Forwarded-Proto`.
    let conn_scheme = client_ip::resolve_scheme(
        req.headers(),
        peer_ip,
        req.app_config().secure(),
        &state.trusted_proxies,
    );
    let conn_remote_addr =
        client_ip::resolve_from_headers(req.headers(), peer_ip, &state.trusted_proxies);
    let headers_py = string_map_to_py_dict(py, &headers, &[])?.unbind();
    // The Python error renderer maps the handler to the API that owns it. The
    // route is known even when its validation failed before the dispatch.
    let request_state = std::sync::OnceLock::new();
    if let Some(handler_id) = handler_id {
        let state_dict = PyDict::new(py);
        state_dict.set_item("_handler_id", handler_id)?;
        let _ = request_state.set(state_dict.unbind());
    }
    Ok(PyRequest {
        method: req.method().as_str().to_owned().into(),
        path: client_path(state.script_name.as_deref(), req.path().to_owned()),
        body: Vec::new(),
        path_params: None,
        query_params: None,
        query_string: req.query_string().to_owned(),
        headers: Some(headers_py),
        cookies: None,
        raw_headers: None,
        raw_cookies: None,
        context: None,
        user: None,
        anonymous_user: pyo3::sync::PyOnceLock::new(),
        state: request_state,
        form_map: None,
        files_map: None,
        meta_cache: std::sync::OnceLock::new(),
        conn_host,
        conn_scheme,
        conn_remote_addr,
        rust_answer: None,
        script_name: state.script_name.clone(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_web::body::MessageBody;

    fn formatted(source: &std::ffi::CStr) -> PyResult<Option<HttpResponse>> {
        Python::initialize();
        Python::attach(|py| formatted_response(py.eval(source, None, None)?))
    }

    #[test]
    fn the_parts_of_the_renderer_make_the_response() {
        let response = formatted(c"(409, [('content-type', 'text/plain'), ('x-a', 'b')], b'no')")
            .unwrap()
            .unwrap();

        assert_eq!(response.status(), StatusCode::CONFLICT);
        assert_eq!(
            response.headers().get("content-type").unwrap(),
            "text/plain"
        );
        assert_eq!(response.headers().get("x-a").unwrap(), "b");
        assert_eq!(response.into_body().try_into_bytes().unwrap(), "no");
    }

    #[test]
    fn none_of_the_renderer_gives_no_response() {
        assert!(formatted(c"None").unwrap().is_none());
    }

    #[test]
    fn a_result_that_is_not_an_error_response_is_refused() {
        // A status below 400, a header name that is not a token, and a coroutine that nothing awaited.
        assert!(formatted(c"(200, [], b'')").is_err());
        assert!(formatted(c"(404, [('bad name', 'v')], b'')").is_err());
        assert!(formatted(c"'pending'").is_err());
    }

    #[test]
    fn a_failed_or_empty_format_keeps_the_default_response() {
        Python::initialize();
        let default = || HttpResponse::NotFound().finish();
        let other = HttpResponse::Gone().finish();

        assert_eq!(
            formatted_or_default(Ok(Some(other)), default()).status(),
            StatusCode::GONE
        );
        assert_eq!(
            formatted_or_default(Ok(None), default()).status(),
            StatusCode::NOT_FOUND
        );
        let failed = Err(PyValueError::new_err("wrong result"));
        assert_eq!(
            formatted_or_default(failed, default()).status(),
            StatusCode::NOT_FOUND
        );
    }
}
