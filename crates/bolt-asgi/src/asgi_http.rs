use actix_web::http::header::{self, HeaderName, HeaderValue};
use actix_web::http::{Method, StatusCode, Version};
use actix_web::{HttpRequest, HttpResponse, web};
use bytes::Bytes;
use futures_util::{StreamExt, stream};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyBytes, PyDict, PyList};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::{Mutex as AsyncMutex, Notify, mpsc, oneshot};

use bolt_core::error::{handle_python_error, handle_python_exception};
use bolt_core::middleware::client_ip::{self, TrustedProxies};
use bolt_core::request::client_path;
use bolt_core::state::{AppState, AsgiMount, TASK_LOCALS};

struct AsgiResponseStart {
    status: StatusCode,
    headers: Vec<(Vec<u8>, Vec<u8>)>,
}

/// What the handler waits for: the response start, or the exception that the
/// app raised before it.
type AsgiStartResult = Result<AsgiResponseStart, Py<PyAny>>;

/// Shared state between `AsgiSend`, `AsgiDoneCallback`, and the Rust handler.
struct AsgiSendState {
    /// Fires once on `http.response.start`. If the coroutine finishes before
    /// that, `AsgiDoneCallback` sends its exception, or drops the sender when
    /// there is none, causing `start_rx` to error. Do not keep the exception
    /// in this state: its traceback refers to `send`, which owns the state.
    response_start_tx: Mutex<Option<oneshot::Sender<AsgiStartResult>>>,
    body_tx: Mutex<Option<mpsc::Sender<Bytes>>>,
    /// Set when the response is over for Bolt: the coroutine finished, the
    /// header timeout fired, or the client went away. After this, `send` is a
    /// no-op (a task that outlives the request must not raise) and `receive`
    /// returns `http.disconnect`.
    closed: AtomicBool,
    /// Wakes a parked `receive()` when `closed` flips.
    response_done: Notify,
}

impl AsgiSendState {
    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        self.response_done.notify_waiters();
    }
}

/// Dropped by Actix when the client goes away: before headers (the handler
/// future is dropped) or mid-body (the body stream is dropped). Also dropped
/// after a complete response, which is a no-op because `body_tx` is gone.
struct ClientGoneGuard {
    state: Arc<AsgiSendState>,
    /// `false` when Bolt itself ends the response early (HEAD), so the drop
    /// does not report a disconnect to an app that still has to send its body.
    armed: bool,
}

impl Drop for ClientGoneGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let in_flight = self
            .state
            .body_tx
            .lock()
            .map(|guard| guard.is_some())
            .unwrap_or(false);
        if in_flight {
            self.state.close();
        }
    }
}

const ASGI_MOUNT_BODY_CHANNEL_CAPACITY: usize = 32;

#[pyclass]
struct AsgiReceive {
    body: Arc<AsyncMutex<Option<Vec<u8>>>>,
    state: Arc<AsgiSendState>,
}

#[pymethods]
impl AsgiReceive {
    fn __call__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let body = self.body.clone();
        let state = self.state.clone();

        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let mut body_guard = body.lock().await;
            if let Some(request_body) = body_guard.take() {
                return Python::attach(|py| {
                    let message = PyDict::new(py);
                    message.set_item("type", "http.request")?;
                    message.set_item("body", PyBytes::new(py, &request_body))?;
                    message.set_item("more_body", false)?;
                    Ok(message.into_any().unbind())
                });
            }
            drop(body_guard);

            // Register the waiter before reading the flag, so a `close()` that
            // lands between the two cannot be missed.
            let notified = state.response_done.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if !state.closed.load(Ordering::Acquire) {
                notified.await;
            }
            Python::attach(|py| {
                let message = PyDict::new(py);
                message.set_item("type", "http.disconnect")?;
                Ok(message.into_any().unbind())
            })
        })
    }
}

#[pyclass]
struct AsgiSend {
    state: Arc<AsgiSendState>,
}

#[pymethods]
impl AsgiSend {
    fn __call__<'py>(
        &self,
        py: Python<'py>,
        message: &Bound<'py, PyDict>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let msg_type: String = message
            .get_item("type")?
            .ok_or_else(|| PyValueError::new_err("Missing ASGI message type"))?
            .extract()?;

        if self.state.closed.load(Ordering::Acquire) {
            return pyo3_async_runtimes::tokio::future_into_py(py, async move { Ok(()) });
        }

        match msg_type.as_str() {
            "http.response.start" => {
                let status_item = message.get_item("status")?.ok_or_else(|| {
                    PyValueError::new_err("Missing status in http.response.start")
                })?;
                // A value that is not an HTTP status is an error of the app. It must not become a 200.
                let status = status_item
                    .extract::<u16>()
                    .ok()
                    .and_then(|code| StatusCode::from_u16(code).ok())
                    .ok_or_else(|| {
                        PyValueError::new_err(format!(
                            "The status in http.response.start must be an int from 100 to 999, got {}",
                            status_item
                                .repr()
                                .map(|repr| repr.to_string())
                                .unwrap_or_else(|_| "?".to_string())
                        ))
                    })?;
                let headers = parse_asgi_headers(message)?;

                let mut start_guard = self
                    .state
                    .response_start_tx
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("Failed to lock response_start_tx"))?;

                match start_guard.take() {
                    Some(tx) => {
                        let _ = tx.send(Ok(AsgiResponseStart { status, headers }));
                    }
                    None => {
                        return Err(PyRuntimeError::new_err(
                            "http.response.start sent more than once",
                        ));
                    }
                }
            }
            "http.response.body" => {
                // ASGI: the start comes first. Before it, the sender of the start is still here.
                let start_pending = self
                    .state
                    .response_start_tx
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("Failed to lock response_start_tx"))?
                    .is_some();
                if start_pending {
                    return Err(PyRuntimeError::new_err(
                        "http.response.body sent before http.response.start",
                    ));
                }
                let body = parse_asgi_body(message)?;
                let more_body = message
                    .get_item("more_body")?
                    .map(|item| item.extract::<bool>())
                    .transpose()?
                    .unwrap_or(false);

                let mut tx_guard = self
                    .state
                    .body_tx
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("Failed to lock body channel"))?;

                let tx = if let Some(ref tx) = *tx_guard {
                    let tx = tx.clone();
                    if !more_body {
                        // Mark the stream as closed immediately so duplicate body messages fail fast.
                        tx_guard.take();
                    }
                    Some(tx)
                } else if more_body || !body.is_empty() {
                    return Err(PyRuntimeError::new_err(
                        "Response body channel is already closed",
                    ));
                } else {
                    None
                };

                return pyo3_async_runtimes::tokio::future_into_py(py, async move {
                    if let Some(tx) = tx
                        && !body.is_empty()
                        && tx.send(Bytes::from(body)).await.is_err()
                    {
                        log::debug!(
                            "ASGI mount: body chunk dropped — receiver already closed \
                                     (request may have timed out or been cancelled)"
                        );
                    }
                    Ok(())
                });
            }
            _ => {
                return Err(PyValueError::new_err(format!(
                    "Unsupported ASGI message type: {}",
                    msg_type
                )));
            }
        }

        pyo3_async_runtimes::tokio::future_into_py(py, async move { Ok(()) })
    }
}

/// Done-callback that closes both channels when the ASGI coroutine finishes,
/// ensuring the body stream always terminates.
#[pyclass]
struct AsgiDoneCallback {
    state: Arc<AsgiSendState>,
}

#[pymethods]
impl AsgiDoneCallback {
    fn __call__(&self, _py: Python<'_>, future: &Bound<'_, PyAny>) {
        match future.call_method0("exception") {
            Err(_) => {
                log::debug!("ASGI mount: coroutine was cancelled");
            }
            Ok(exc) if !exc.is_none() => {
                log::error!(
                    "ASGI mount: coroutine raised an exception: {}",
                    describe_exception(&exc)
                );
                if let Ok(mut guard) = self.state.response_start_tx.lock()
                    && let Some(tx) = guard.take()
                {
                    let _ = tx.send(Err(exc.unbind()));
                }
            }
            Ok(_) => {}
        }

        // Drop channels so the handler observes end-of-stream / error.
        if let Ok(mut guard) = self.state.response_start_tx.lock() {
            guard.take();
        }
        if let Ok(mut guard) = self.state.body_tx.lock() {
            guard.take();
        }

        self.state.close();
    }
}

/// The type and the text of an exception, for the log. A lone surrogate in the
/// text, for example from `os.fsdecode`, does not remove the rest of the text.
fn describe_exception(exc: &Bound<'_, PyAny>) -> String {
    let exc_type = exc
        .get_type()
        .name()
        .map(|name| name.to_string())
        .unwrap_or_else(|_| "Exception".to_string());
    let text = exc
        .str()
        .map(|text| text.to_string_lossy().into_owned())
        .unwrap_or_else(|_| "<unprintable exception>".to_string());
    format!("{exc_type}: {text}")
}

fn parse_asgi_headers(message: &Bound<'_, PyDict>) -> PyResult<Vec<(Vec<u8>, Vec<u8>)>> {
    let mut headers = Vec::new();
    if let Some(headers_obj) = message.get_item("headers")? {
        for header in headers_obj.try_iter()? {
            let header = header?;
            let pair: Vec<PyBackedBytes> = header.extract()?;
            if pair.len() != 2 {
                return Err(PyValueError::new_err(
                    "ASGI headers must be [name, value] byte pairs",
                ));
            }
            headers.push((pair[0].as_ref().to_vec(), pair[1].as_ref().to_vec()));
        }
    }
    Ok(headers)
}

fn parse_asgi_body(message: &Bound<'_, PyDict>) -> PyResult<Vec<u8>> {
    let Some(body_obj) = message.get_item("body")? else {
        return Ok(Vec::new());
    };

    if body_obj.is_none() {
        return Ok(Vec::new());
    }

    if let Ok(body_bytes) = body_obj.cast::<PyBytes>() {
        return Ok(body_bytes.as_bytes().to_vec());
    }

    if let Ok(body_bytes) = body_obj.extract::<PyBackedBytes>() {
        return Ok(body_bytes.as_ref().to_vec());
    }

    body_obj.extract::<Vec<u8>>()
}

#[inline]
fn parse_host_port(host: &str, scheme: &str) -> (String, u16) {
    let default_port = if scheme.eq_ignore_ascii_case("https") {
        443
    } else {
        80
    };

    if let Some(bracket_end) = host.find(']') {
        if host.len() > bracket_end + 2
            && host.as_bytes()[bracket_end + 1] == b':'
            && let Ok(port) = host[bracket_end + 2..].parse::<u16>()
        {
            return (host[..bracket_end + 1].to_string(), port);
        }
        return (host[..bracket_end + 1].to_string(), default_port);
    }

    if let Some((name, port)) = host.rsplit_once(':')
        && let Ok(parsed_port) = port.parse::<u16>()
    {
        return (name.to_string(), parsed_port);
    }

    (host.to_string(), default_port)
}

#[inline]
fn mounted_subpath(request_path: &str, mount_prefix: &str) -> String {
    if mount_prefix == "/" {
        return request_path.to_string();
    }

    if request_path == mount_prefix {
        return "/".to_string();
    }

    if let Some(path) = request_path.strip_prefix(mount_prefix) {
        if path.is_empty() {
            "/".to_string()
        } else {
            path.to_string()
        }
    } else {
        request_path.to_string()
    }
}

/// The request host from `Host`, else from the request URI.
///
/// Actix's `connection_info().host()` reads `Forwarded` and `X-Forwarded-Host`
/// first, from any peer. Django reads `X-Forwarded-Host` from the scope headers
/// itself, and only with `USE_X_FORWARDED_HOST`.
fn request_host(req: &HttpRequest) -> &str {
    req.headers()
        .get(header::HOST)
        .and_then(|value| value.to_str().ok())
        .or_else(|| req.uri().authority().map(|authority| authority.as_str()))
        .unwrap_or_else(|| req.app_config().host())
}

/// Build the ASGI scope of a request to a mounted app.
///
/// `path` is the path under the mount. `root_path` is the mount point that
/// the client sees: the script name (`FORCE_SCRIPT_NAME`), then the mount
/// prefix. An app builds its URLs from it, as a WSGI app does from `SCRIPT_NAME`.
fn build_scope(
    py: Python<'_>,
    req: &HttpRequest,
    mount: &AsgiMount,
    trusted_proxies: &TrustedProxies,
    script_name: Option<&str>,
) -> PyResult<Py<PyDict>> {
    let scope = PyDict::new(py);
    let asgi_info = PyDict::new(py);
    asgi_info.set_item("version", "3.0")?;
    asgi_info.set_item("spec_version", "2.3")?;
    scope.set_item("asgi", asgi_info)?;

    scope.set_item("type", "http")?;
    scope.set_item(
        "http_version",
        match req.version() {
            Version::HTTP_09 => "0.9",
            Version::HTTP_10 => "1",
            Version::HTTP_11 => "1.1",
            Version::HTTP_2 => "2",
            Version::HTTP_3 => "3",
            _ => "1.1",
        },
    )?;
    scope.set_item("method", req.method().as_str())?;

    // Actix's `connection_info().scheme()` believes `X-Forwarded-Proto` from
    // any peer. Django reads this value for `request.is_secure()`.
    let scheme = client_ip::resolve_scheme(
        req.headers(),
        req.peer_addr().map(|address| address.ip()),
        req.app_config().secure(),
        trusted_proxies,
    );
    scope.set_item("scheme", scheme)?;

    let request_path = req.path();
    let subpath = mounted_subpath(request_path, &mount.prefix);
    // ASGI: `path` is percent-decoded and `raw_path` keeps the request bytes,
    // as in the WebSocket scope. Django matches its URL patterns with `path`.
    let path =
        String::from_utf8_lossy(&urlencoding::decode_binary(subpath.as_bytes())).into_owned();
    scope.set_item("path", path)?;
    scope.set_item("raw_path", PyBytes::new(py, subpath.as_bytes()))?;
    scope.set_item(
        "query_string",
        PyBytes::new(py, req.query_string().as_bytes()),
    )?;
    let mount_prefix = if mount.prefix == "/" {
        ""
    } else {
        &mount.prefix
    };
    scope.set_item(
        "root_path",
        client_path(script_name, mount_prefix.to_owned()),
    )?;

    let headers = PyList::empty(py);
    for (name, value) in req.headers() {
        headers.append((
            PyBytes::new(py, name.as_str().as_bytes()),
            PyBytes::new(py, value.as_bytes()),
        ))?;
    }

    if !req.headers().contains_key("host") {
        headers.append((
            PyBytes::new(py, b"host"),
            PyBytes::new(py, request_host(req).as_bytes()),
        ))?;
    }

    scope.set_item("headers", headers)?;

    let (server_host, server_port) = parse_host_port(request_host(req), scheme);
    scope.set_item("server", (server_host, server_port))?;

    // Same rule as `REMOTE_ADDR` on Bolt routes: forwarding headers name the
    // client only when the peer is in BOLT_TRUSTED_PROXIES. Actix's
    // `realip_remote_addr()` believes them from any peer.
    let client_host = client_ip::resolve_from_headers(
        req.headers(),
        req.peer_addr().map(|address| address.ip()),
        trusted_proxies,
    )
    .map(|address| address.to_string())
    .unwrap_or_else(|| "127.0.0.1".to_string());
    scope.set_item("client", (client_host, 0u16))?;

    scope.set_item("extensions", PyDict::new(py))?;
    Ok(scope.unbind())
}

/// Submit a coroutine to the Python asyncio event loop via `run_coroutine_threadsafe`.
/// Returns the `concurrent.futures.Future` wrapping the asyncio task.
///
/// Mounted ASGI apps run on the startup/selector loop, not the WorkerLoop that
/// owns Bolt route coroutines (see `worker_loop::get_loop`) — so a mount cannot
/// share an asyncio future, queue, or lock with a Bolt handler.
fn submit_to_event_loop(py: Python<'_>, coroutine: Py<PyAny>) -> PyResult<Py<PyAny>> {
    let locals = TASK_LOCALS
        .get()
        .ok_or_else(|| PyRuntimeError::new_err("Asyncio loop not initialized"))?;
    let event_loop = locals.event_loop(py);
    let asyncio = py.import("asyncio")?;
    // A custom factory can run the app inside create_task. SystemExit there
    // would leave the concurrent future pending until the mount times out.
    let coroutine = if event_loop.call_method0("get_task_factory")?.is_none() {
        coroutine
    } else {
        py.import("django_bolt._bridge")?
            .call_method1("_defer_mount", (coroutine,))?
            .unbind()
    };
    let future =
        asyncio.call_method1("run_coroutine_threadsafe", (coroutine.bind(py), event_loop))?;
    Ok(future.unbind())
}

/// Handle a request by delegating to an HTTP ASGI mount.
///
/// Streams the response: body chunks are forwarded via mpsc as they arrive,
/// so SSE/chunked streaming works in real time. `asgi_mount_timeout` applies
/// only to the initial `http.response.start`; the body streams indefinitely.
pub async fn handle_asgi_mount_request(
    req: HttpRequest,
    mut payload: web::Payload,
    mount: &AsgiMount,
    state: &AppState,
) -> HttpResponse {
    let AppState {
        debug,
        max_payload_size,
        asgi_mount_timeout,
        ..
    } = *state;
    // 1. Buffer request body.
    // NOTE: This read loop currently has no timeout. Slow-client request body timeouts
    // should be enforced at the edge proxy/load balancer for now.
    let mut request_body = Vec::new();
    while let Some(chunk) = payload.next().await {
        match chunk {
            Ok(data) => {
                if request_body.len().saturating_add(data.len()) > max_payload_size {
                    return HttpResponse::PayloadTooLarge()
                        .content_type("text/plain; charset=utf-8")
                        .body(format!(
                            "Request body too large for ASGI mount (limit: {} bytes)",
                            max_payload_size
                        ));
                }
                request_body.extend_from_slice(&data);
            }
            Err(err) => {
                return HttpResponse::BadRequest()
                    .content_type("text/plain; charset=utf-8")
                    .body(format!("Failed to read request body: {}", err));
            }
        }
    }

    // 2. Build scope/protocol objects, submit coroutine, register done-callback.
    //
    // run_coroutine_threadsafe and add_done_callback are non-blocking Python
    // calls, so we do everything in one inline GIL acquisition instead of
    // dispatching through spawn_blocking.
    let (body_tx, body_rx) = mpsc::channel::<Bytes>(ASGI_MOUNT_BODY_CHANNEL_CAPACITY);
    let (start_tx, start_rx) = oneshot::channel::<AsgiStartResult>();

    let send_state = Arc::new(AsgiSendState {
        response_start_tx: Mutex::new(Some(start_tx)),
        body_tx: Mutex::new(Some(body_tx)),
        closed: AtomicBool::new(false),
        response_done: Notify::new(),
    });
    let mut client_gone = ClientGoneGuard {
        state: send_state.clone(),
        armed: true,
    };

    let py_future: Py<PyAny> = match Python::attach(|py| -> PyResult<Py<PyAny>> {
        let scope = build_scope(
            py,
            &req,
            mount,
            &state.trusted_proxies,
            state.script_name.as_deref(),
        )?;
        let receive_obj = Py::new(
            py,
            AsgiReceive {
                body: Arc::new(AsyncMutex::new(Some(request_body))),
                state: send_state.clone(),
            },
        )?;
        let send_obj = Py::new(
            py,
            AsgiSend {
                state: send_state.clone(),
            },
        )?;
        let coroutine = mount.app.call1(py, (scope, receive_obj, send_obj))?;

        let py_future = submit_to_event_loop(py, coroutine)?;
        let callback = Py::new(
            py,
            AsgiDoneCallback {
                state: send_state.clone(),
            },
        )?;
        py_future
            .bind(py)
            .call_method1("add_done_callback", (callback,))?;
        Ok(py_future)
    }) {
        Ok(f) => f,
        Err(err) => {
            return Python::attach(|py| {
                log::error!(
                    "ASGI mount: could not start the app: {}",
                    describe_exception(err.value(py))
                );
                handle_python_error(py, err, req.path(), req.method().as_str(), debug)
            });
        }
    };

    // 3. Wait for http.response.start (with timeout).
    let response_start = tokio::select! {
        result = start_rx => {
            match result {
                Ok(Ok(start)) => start,
                // The client gets the exception text only with DEBUG=True.
                Ok(Err(exc)) => {
                    return Python::attach(|py| {
                        handle_python_exception(
                            py,
                            exc.bind(py),
                            req.path(),
                            req.method().as_str(),
                            debug,
                        )
                    });
                }
                Err(_) => {
                    return HttpResponse::InternalServerError()
                        .content_type("text/plain; charset=utf-8")
                        .body("ASGI app did not send http.response.start");
                }
            }
        }
        _ = tokio::time::sleep(asgi_mount_timeout) => {
            send_state.close();
            Python::attach(|py| {
                let _ = py_future.call_method0(py, "cancel");
            });
            return HttpResponse::GatewayTimeout()
                .content_type("text/plain; charset=utf-8")
                .body(format!(
                    "ASGI mount timed out after {:.3} seconds waiting for response headers",
                    asgi_mount_timeout.as_secs_f64()
                ));
        }
    };

    // 4. Build and stream the response.
    let mut builder = HttpResponse::build(response_start.status);

    let mut is_event_stream = false;
    for (name_bytes, value_bytes) in response_start.headers {
        match HeaderName::from_bytes(&name_bytes) {
            Ok(name) => match HeaderValue::from_bytes(&value_bytes) {
                Ok(value) => {
                    if name == "content-type" && value.as_bytes().starts_with(b"text/event-stream")
                    {
                        is_event_stream = true;
                    }
                    builder.append_header((name, value));
                }
                Err(_) => {
                    log::warn!(
                        "ASGI mount: dropping response header {:?} — value contains \
                         invalid bytes (embedded CR/LF or non-ASCII)",
                        String::from_utf8_lossy(&name_bytes)
                    );
                }
            },
            Err(_) => {
                log::warn!(
                    "ASGI mount: dropping response header with invalid name bytes: {:?}",
                    String::from_utf8_lossy(&name_bytes)
                );
            }
        }
    }

    // SSE: add anti-buffering headers (mirrors the native django-bolt SSE path).
    // Content-Encoding: identity tells our CompressionMiddleware to skip
    // compression (it strips the header before sending). Without this, the
    // compressor buffers chunks and the browser receives nothing until flush.
    if is_event_stream {
        builder.insert_header(("X-Accel-Buffering", "no"));
        builder.insert_header(("Cache-Control", "no-cache, no-store, must-revalidate"));
        builder.insert_header(("Pragma", "no-cache"));
        builder.insert_header(("Expires", "0"));
        builder.insert_header(("Content-Encoding", "identity"));
    }

    if req.method() == Method::HEAD {
        // The body channel stays open; the app's body messages are dropped.
        client_gone.armed = false;
        return builder.body(Vec::<u8>::new());
    }

    // The guard rides along with the stream: Actix drops it when the client
    // disconnects mid-body, which flips `closed` and wakes `receive()`.
    let body_stream = stream::unfold((body_rx, client_gone), |(mut rx, guard)| async move {
        rx.recv()
            .await
            .map(|chunk| (Ok::<Bytes, std::io::Error>(chunk), (rx, guard)))
    });
    builder.streaming(body_stream)
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_web::test::TestRequest;

    #[test]
    fn request_host_ignores_forwarding_headers() {
        let req = TestRequest::default()
            .insert_header(("host", "example.com"))
            .insert_header(("x-forwarded-host", "evil.example"))
            .insert_header(("forwarded", "host=evil.example"))
            .to_http_request();
        assert_eq!(request_host(&req), "example.com");
    }

    #[test]
    fn request_host_without_a_host_header_ignores_forwarding_headers() {
        let from_uri = TestRequest::with_uri("http://example.com/path")
            .insert_header(("x-forwarded-host", "evil.example"))
            .to_http_request();
        assert_eq!(request_host(&from_uri), "example.com");

        let from_config = TestRequest::with_uri("/path")
            .insert_header(("x-forwarded-host", "evil.example"))
            .insert_header(("forwarded", "host=evil.example"))
            .to_http_request();
        assert_eq!(request_host(&from_config), from_config.app_config().host());
        assert_ne!(request_host(&from_config), "evil.example");
    }
}
