use actix_web::HttpResponse;
use pyo3::prelude::*;
use pyo3::types::PyString;
use std::borrow::Cow;
use std::sync::atomic::{AtomicBool, Ordering};

use crate::settings::DjangoSettings;

/// What a framework error response is, for the error formatter of the app.
///
/// The builders of the error responses put it in the response extensions.
/// The handler gives it to the formatter, if the app has one. Without a
/// formatter, the default body of the response goes to the client.
pub enum ErrorInfo {
    /// An error that the Rust core finds, for example a failed guard.
    Core {
        /// A stable name, for example "not_authenticated" or "rate_limited".
        kind: &'static str,
        /// A message for a human.
        detail: Cow<'static, str>,
        /// The field errors, as a JSON list of objects with "loc", "msg" and "type".
        errors: Option<serde_json::Value>,
        /// More data, for example `{"retry_after": 3}` for a rate limit.
        extra: Option<serde_json::Value>,
        /// The cause of a server error, for the log. The formatter does not get it.
        reason: Option<String>,
    },
    /// A Python exception that reached Rust. Python describes it.
    Exception(Py<PyAny>),
}

impl ErrorInfo {
    pub fn core(kind: &'static str, detail: impl Into<Cow<'static, str>>) -> Self {
        Self::Core {
            kind,
            detail: detail.into(),
            errors: None,
            extra: None,
            reason: None,
        }
    }

    /// A 500 of the Rust core. The client gets no detail, and `reason` goes to the log.
    pub fn internal(reason: String) -> Self {
        Self::Core {
            kind: "internal_error",
            detail: Cow::Borrowed("Internal Server Error"),
            errors: None,
            extra: None,
            reason: Some(reason),
        }
    }
}

/// True when an app in this process has an error formatter. Startup sets it.
static ERROR_INFO_ENABLED: AtomicBool = AtomicBool::new(false);

/// Make the error builders record `ErrorInfo`. Startup calls this when an app
/// has an error formatter.
pub fn enable_error_info() {
    ERROR_INFO_ENABLED.store(true, Ordering::Relaxed);
}

/// Whether the error renderer is a coroutine function. Python gives one only
/// for an async formatter that can suspend. Startup calls this one time.
pub fn renderer_awaits(py: Python<'_>, renderer: Option<&Py<PyAny>>) -> PyResult<bool> {
    match renderer {
        Some(renderer) => py
            .import("inspect")?
            .call_method1("iscoroutinefunction", (renderer,))?
            .extract(),
        None => Ok(false),
    }
}

/// Put the `ErrorInfo` that `info` makes in the extensions of an error response.
///
/// `info` runs only when an app in this process has an error formatter.
/// Without one, an error response costs one load of a flag more than before.
#[inline]
pub fn with_error_info(response: HttpResponse, info: impl FnOnce() -> ErrorInfo) -> HttpResponse {
    with_error_info_if(ERROR_INFO_ENABLED.load(Ordering::Relaxed), response, info)
}

#[inline]
fn with_error_info_if(
    enabled: bool,
    response: HttpResponse,
    info: impl FnOnce() -> ErrorInfo,
) -> HttpResponse {
    if enabled {
        insert_error_info(response, info())
    } else {
        response
    }
}

#[cold]
fn insert_error_info(mut response: HttpResponse, info: ErrorInfo) -> HttpResponse {
    response.extensions_mut().insert(info);
    response
}

/// A 500 with a JSON `detail` message.
pub fn internal_error_response(detail: &str) -> HttpResponse {
    HttpResponse::InternalServerError()
        .content_type("application/json")
        .body(format!(r#"{{"detail":"{}"}}"#, escape_json(detail)))
}

/// Handle Python exception and convert to HTTP response
pub fn handle_python_exception(
    py: Python,
    exc: &Bound<PyAny>,
    path: &str,
    method: &str,
    debug: bool,
) -> HttpResponse {
    let response = default_exception_response(py, exc, path, method, debug);
    with_error_info(response, || ErrorInfo::Exception(exc.clone().unbind()))
}

fn default_exception_response(
    py: Python,
    exc: &Bound<PyAny>,
    path: &str,
    method: &str,
    debug: bool,
) -> HttpResponse {
    // Override debug flag with Django's DEBUG setting (for dynamic checking).
    // Startup rejects a DEBUG that is not a bool, but a test can change DEBUG
    // later. Then report the error and keep the DEBUG value of startup.
    let debug =
        match DjangoSettings::load(py).and_then(|settings| settings.truth_flag("DEBUG", debug)) {
            Ok(debug) => debug,
            Err(err) => {
                eprintln!("[django-bolt] Warning: {err} Using DEBUG={debug} from startup.");
                debug
            }
        };
    // Generic exception handling
    let (detail, extra_info) = if debug {
        let exc_str = exc.to_string();
        let exc_type = exc
            .get_type()
            .name()
            .ok()
            .map(|s| s.to_string())
            .unwrap_or_else(|| "Exception".to_string());
        // Include traceback in debug mode - already in GIL context via py parameter
        let traceback = (|| -> PyResult<String> {
            let traceback_module = py.import("traceback")?;
            let format_exception = traceback_module.getattr("format_exception")?;
            let exc_type = exc.get_type();
            let tb_attr = exc.getattr("__traceback__")?;
            let tb = format_exception.call1((exc_type, exc, tb_attr))?;
            // The text can have a lone surrogate, which is not valid in a Rust string.
            let text = PyString::new(py, "").call_method1("join", (tb,))?;
            Ok(text.cast::<PyString>()?.to_string_lossy().into_owned())
        })()
        .unwrap_or_else(|_| "Traceback unavailable".to_string());

        (
            format!("{}: {}", exc_type, exc_str),
            Some(format!(
                r#"{{"exception":"{}","exception_type":"{}","traceback":"{}","path":"{}","method":"{}"}}"#,
                escape_json(&exc_str),
                escape_json(&exc_type),
                escape_json(&traceback),
                escape_json(path),
                escape_json(method),
            )),
        )
    } else {
        ("Internal Server Error".to_string(), None)
    };

    let body = if let Some(extra) = extra_info {
        format!(
            r#"{{"detail":"{}","extra":{}}}"#,
            escape_json(&detail),
            extra
        )
    } else {
        format!(r#"{{"detail":"{}"}}"#, escape_json(&detail))
    };

    HttpResponse::InternalServerError()
        .content_type("application/json")
        .body(body)
}

/// Escape a string for the inside of a JSON string. Each control character is
/// escaped, so the body stays valid JSON.
fn escape_json(s: &str) -> String {
    let quoted = serde_json::to_string(s).expect("a str always serializes to JSON");
    quoted[1..quoted.len() - 1].to_owned()
}

/// Handle Python errors and convert to HTTP response
/// OPTIMIZATION: #[inline(never)] on error path - keeps hot path code smaller
#[inline(never)]
pub fn handle_python_error(
    py: Python<'_>,
    err: PyErr,
    path: &str,
    method: &str,
    debug: bool,
) -> HttpResponse {
    err.restore(py);
    if let Some(exc) = PyErr::take(py) {
        let exc_value = exc.value(py);
        handle_python_exception(py, exc_value, path, method, debug)
    } else {
        let response = internal_error_response("Handler execution error");
        with_error_info(response, || {
            ErrorInfo::internal("Handler execution error".to_string())
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn without_an_error_formatter_the_error_info_is_not_made() {
        let response = with_error_info_if(false, HttpResponse::NotFound().finish(), || {
            panic!("no app has an error formatter, so the info must not be made")
        });
        assert!(response.extensions().get::<ErrorInfo>().is_none());
    }

    #[test]
    fn with_an_error_formatter_the_error_info_is_in_the_extensions() {
        let response = with_error_info_if(true, HttpResponse::NotFound().finish(), || {
            ErrorInfo::core("not_found", "Not Found")
        });
        assert!(matches!(
            response.extensions().get::<ErrorInfo>(),
            Some(ErrorInfo::Core {
                kind: "not_found",
                ..
            })
        ));
    }

    #[test]
    fn only_a_coroutine_function_is_a_renderer_that_awaits() {
        Python::initialize();
        Python::attach(|py| {
            let renderers = pyo3::types::PyDict::new(py);
            py.run(
                c"
import functools

def sync_renderer(*arguments): return None
async def async_renderer(arguments): return None
bound_async_renderer = functools.partial(async_renderer)
bound_sync_renderer = functools.partial(sync_renderer)
",
                Some(&renderers),
                None,
            )
            .unwrap();
            let awaits = |name: &str| {
                let renderer = renderers.get_item(name).unwrap().unwrap().unbind();
                renderer_awaits(py, Some(&renderer)).unwrap()
            };
            assert!(awaits("async_renderer"));
            assert!(awaits("bound_async_renderer"));
            assert!(!awaits("sync_renderer"));
            assert!(!awaits("bound_sync_renderer"));
            assert!(!renderer_awaits(py, None).unwrap());
        });
    }

    /// The status, the content type and the JSON body of an error response.
    fn json_parts(response: HttpResponse) -> (u16, String, serde_json::Value) {
        let status = response.status().as_u16();
        let content_type = response.headers().get("content-type").unwrap();
        let content_type = content_type.to_str().unwrap().to_string();
        let Ok(body) = actix_web::body::MessageBody::try_into_bytes(response.into_body()) else {
            panic!("the body of an error response is complete bytes");
        };
        (status, content_type, serde_json::from_slice(&body).unwrap())
    }

    #[test]
    fn internal_error_response_is_a_500_with_the_detail_as_json() {
        let (status, content_type, body) = json_parts(internal_error_response("bad \"wire\"\n"));
        assert_eq!(status, 500);
        assert_eq!(content_type, "application/json");
        assert_eq!(body, serde_json::json!({"detail": "bad \"wire\"\n"}));
    }

    /// Without DEBUG, the client does not get the text of the exception.
    #[test]
    fn a_python_error_is_a_500_that_hides_the_exception() {
        Python::initialize();
        Python::attach(|py| {
            let err = pyo3::exceptions::PyValueError::new_err("secret value");
            let response = handle_python_error(py, err, "/items", "GET", false);
            let (status, content_type, body) = json_parts(response);
            assert_eq!(status, 500);
            assert_eq!(content_type, "application/json");
            assert_eq!(body, serde_json::json!({"detail": "Internal Server Error"}));
        });
    }

    #[test]
    fn test_escape_json() {
        assert_eq!(escape_json(r#"Hello "World""#), r#"Hello \"World\""#);
        assert_eq!(escape_json("Line1\nLine2"), "Line1\\nLine2");
        assert_eq!(escape_json("Tab\there"), "Tab\\there");
        assert_eq!(escape_json(r"C:\temp"), r"C:\\temp");
        assert_eq!(escape_json("bell\x07 nul\x00"), "bell\\u0007 nul\\u0000");
    }

    #[test]
    fn escape_json_gives_a_valid_json_string_for_each_control_character() {
        let text: String = (0u8..0x20).map(char::from).chain("\"\\é".chars()).collect();
        let quoted = format!("\"{}\"", escape_json(&text));
        assert_eq!(serde_json::from_str::<String>(&quoted).unwrap(), text);
    }
}
