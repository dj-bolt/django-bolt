use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyDict, PyString};

use crate::body_stream::BodyStream;
use ahash::AHashMap;
use bytes::Bytes;
use std::borrow::Cow;
use std::net::IpAddr;
use std::sync::{Arc, OnceLock};

/// `django_bolt.auth.anonymous.new_anonymous_user`, imported on the first read of an unset `request.user`.
static NEW_ANONYMOUS_USER: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Give the `request.META` key of the header `name`. `name` must be lowercase.
///
/// META writes `-` as `_`, so `x_forwarded_for` and `x-forwarded-for` would
/// get the same key. Then a client could replace the value of a header that a
/// proxy sets. Thus a name with `_` gets no key, as in Django's runserver, its
/// `ASGIRequest`, gunicorn and nginx.
#[inline]
pub fn meta_header_key(name: &str) -> Option<Cow<'static, str>> {
    if name.contains('_') {
        return None;
    }
    match name {
        "content-type" => Some(Cow::Borrowed("CONTENT_TYPE")),
        "content-length" => Some(Cow::Borrowed("CONTENT_LENGTH")),
        _ => Some(Cow::Owned(format!(
            "HTTP_{}",
            name.to_uppercase().replace('-', "_")
        ))),
    }
}

/// Parse host:port from Actix's connection_info().host()
/// Returns (hostname, port_string) - port defaults to "443" for HTTPS, else "80"
#[inline]
fn parse_host_port<'a>(host: &'a str, scheme: &str) -> (&'a str, u16) {
    let default_port = if scheme.eq_ignore_ascii_case("https") {
        443
    } else {
        80
    };

    // IPv6 with brackets: [::1]:8080 or [::1]
    if let Some(bracket_end) = host.find(']') {
        // Check for port after closing bracket
        if host.len() > bracket_end + 2
            && host.as_bytes()[bracket_end + 1] == b':'
            && let Ok(port) = host[bracket_end + 2..].parse::<u16>()
        {
            return (&host[..bracket_end + 1], port);
        }
        return (&host[..bracket_end + 1], default_port);
    }
    // IPv4/hostname: split on last colon
    match host.rsplit_once(':') {
        Some((name, port)) => match port.parse::<u16>() {
            Ok(parsed) => (name, parsed),
            Err(_) => (host, default_port),
        },
        _ => (host, default_port),
    }
}

#[pyclass]
pub struct PyRequest {
    /// HTTP method. Borrowed static for the fixed routable set (no per-request
    /// alloc); owned only for unusual methods on test paths.
    pub method: Cow<'static, str>,
    /// The path of the client: the script name with no trailing slash, then
    /// the path info. Build it with `client_path`. Without a script name, it
    /// is the path info.
    pub path: String,
    pub body: Vec<u8>,
    /// The body of a request that reads `request.stream()`. `body` is then empty.
    /// A read of `request.body` loads the stream into memory.
    pub body_stream: Option<Py<BodyStream>>,
    /// Path parameters - None when no path params (saves 1 PyDict alloc per request)
    pub path_params: Option<Py<PyDict>>,
    /// Query parameters - None when no query params (saves 1 PyDict alloc per request)
    pub query_params: Option<Py<PyDict>>,
    /// The query string as the client sent it, still encoded. It is empty when
    /// the request has no query, or when the route does not read the query.
    /// `META["QUERY_STRING"]`, `get_full_path()` and `build_absolute_uri()` use it.
    pub query_string: String,
    /// Headers - None when handler doesn't need headers (saves 1 PyDict alloc per request)
    pub headers: Option<Py<PyDict>>,
    /// Cookies - None when handler doesn't need cookies (saves 1 PyDict alloc per request)
    pub cookies: Option<Py<PyDict>>,
    /// The header strings as they arrived. Set only when a typed header
    /// replaced its string in `headers`. `META` is built from them.
    pub raw_headers: Option<AHashMap<String, String>>,
    /// The cookie strings as they arrived. Set only when a typed cookie
    /// replaced its string in `cookies`. `raw_cookies` is built from them.
    pub raw_cookies: Option<AHashMap<String, String>>,
    pub context: Option<Py<PyDict>>, // Middleware context data
    /// The user that Bolt auth, a middleware or the app set. None when no one set it.
    pub user: Option<Py<PyAny>>,
    /// The anonymous user that `request.user` gives when `user` is None.
    /// Made on the first read only, so a request that does not read the user
    /// pays nothing. One object for each request, as in Django.
    pub anonymous_user: PyOnceLock<Py<PyAny>>,
    /// Lazy state dict for middleware AND dynamic attributes (e.g. _messages, _bolt_prebound_args).
    /// Only allocated on first access, so fast-path handlers with no prebound args pay zero cost.
    pub state: OnceLock<Py<PyDict>>,
    /// Form data - pre-typed by Rust. None when no form data (saves 1 PyDict alloc per request).
    pub form_map: Option<Py<PyDict>>,
    /// Files data. None when no file uploads (saves 1 PyDict alloc per request).
    pub files_map: Option<Py<PyDict>>,
    /// Lazy cached META dict for Django template compatibility
    /// Uses OnceLock for thread-safe lazy initialization (required by PyO3's pyclass)
    pub meta_cache: OnceLock<Py<PyDict>>,
    /// Connection info from Actix's connection_info() - handles proxies correctly
    /// Host (may include port): "example.com:8080" or "[::1]:8080"
    pub conn_host: String,
    /// Scheme: "http" or "https", from `client_ip::resolve_scheme`. Only a
    /// trusted proxy sets it with `X-Forwarded-Proto`. Empty when headers were
    /// not extracted.
    pub conn_scheme: &'static str,
    /// Resolved client address. Formatted only when `META` is read.
    pub conn_remote_addr: Option<IpAddr>,
    /// The ResponseWireV1 of a response that Rust gave before the handler.
    /// The middleware chain returns it, and the handler does not run.
    pub rust_answer: Option<Py<PyAny>>,
    /// `FORCE_SCRIPT_NAME` of the app, as the setting gives it. None when it
    /// is not set. The proxy removed it from the path that the router matched.
    pub script_name: Option<Arc<str>>,
}

/// The script name as the path of the client starts with it: with no trailing slash.
#[inline]
fn script_name_in_path(script_name: Option<&str>) -> &str {
    script_name.map_or("", |name| name.trim_end_matches('/'))
}

/// The path of the client for `path_info`: the script name with no trailing
/// slash, then the path info, as Django's `WSGIRequest.path`.
pub fn client_path(script_name: Option<&str>, path_info: String) -> String {
    let script_name = script_name_in_path(script_name);
    if script_name.is_empty() {
        return path_info;
    }
    let mut path = String::with_capacity(script_name.len() + path_info.len());
    path.push_str(script_name);
    path.push_str(&path_info);
    path
}

impl PyRequest {
    /// The path without the script name. The router matched this path.
    #[inline]
    fn path_info_str(&self) -> &str {
        let script_name = script_name_in_path(self.script_name.as_deref());
        self.path.strip_prefix(script_name).unwrap_or(&self.path)
    }

    /// The scheme of the request: "http" or "https". A request with no
    /// resolved scheme is "http", because Bolt does not end TLS.
    #[inline]
    fn resolved_scheme(&self) -> &'static str {
        if self.conn_scheme.is_empty() {
            "http"
        } else {
            self.conn_scheme
        }
    }

    /// The body as bytes. The first read of a streamed body waits for its end.
    fn body_bytes(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let body = match &self.body_stream {
            Some(stream) => stream.get().load(py)?.as_ref(),
            None => self.body.as_slice(),
        };
        Ok(PyBytes::new(py, body).into_any().unbind())
    }

    #[inline]
    fn dict_or_empty<'py>(value: &Option<Py<PyDict>>, py: Python<'py>) -> Py<PyDict> {
        match value {
            Some(d) => d.clone_ref(py),
            None => PyDict::new(py).unbind(),
        }
    }
}

#[pymethods]
impl PyRequest {
    /// OPTIMIZATION: #[inline] on hot path getters
    #[getter]
    #[inline]
    fn method(&self) -> &str {
        &self.method
    }

    /// The path of the client: the script name, then the path info (Django-compatible).
    #[getter]
    #[inline]
    fn path(&self) -> &str {
        &self.path
    }

    /// The path without the script name (Django-compatible). The router matched it.
    #[getter]
    #[inline]
    fn path_info(&self) -> &str {
        self.path_info_str()
    }

    #[getter]
    #[inline]
    fn body<'py>(&self, py: Python<'py>) -> PyResult<Py<PyAny>> {
        self.body_bytes(py)
    }

    /// The body as an iterator of chunks, for `async for` and for `for`. A body
    /// that is in memory is one chunk. Each call gives the same iterator.
    fn stream(slf: &Bound<'_, Self>) -> PyResult<Py<BodyStream>> {
        let py = slf.py();
        // A thread that waits in `request.body` has a shared borrow, so take the
        // exclusive one only for a body that was in memory from the start.
        if let Some(stream) = &slf.borrow().body_stream {
            return Ok(stream.clone_ref(py));
        }
        let mut request = slf.borrow_mut();
        let body = Bytes::from(std::mem::take(&mut request.body));
        let stream = Py::new(py, BodyStream::buffered(body))?;
        request.body_stream = Some(stream.clone_ref(py));
        Ok(stream)
    }

    /// Whether a read of `request.body` waits for the client.
    #[getter]
    fn _streams_body(&self) -> bool {
        self.body_stream
            .as_ref()
            .is_some_and(|stream| !stream.get().is_loaded())
    }

    /// Read a streamed body into memory, for a middleware that runs on the
    /// event loop and reads `request.body` there. Only for `_streams_body`.
    fn _load_body<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.body_stream {
            Some(stream) => stream.get().load_async(py),
            None => Err(pyo3::exceptions::PyRuntimeError::new_err(
                "the body of this request is in memory",
            )),
        }
    }

    #[getter]
    #[inline]
    fn context<'py>(&self, py: Python<'py>) -> Py<PyAny> {
        match &self.context {
            Some(ctx) => ctx.clone_ref(py).into_any(),
            None => py.None(),
        }
    }

    /// Get the user of the request.
    ///
    /// Returns:
    /// - The user that was set: a LazyUser proxy from Bolt auth, which loads
    ///   the user on the first attribute read, or the user that Django's
    ///   AuthenticationMiddleware or the app set.
    /// - Otherwise, Django's AnonymousUser, as Django's AuthenticationMiddleware
    ///   gives. `await request.auser()` gives the same object. Without
    ///   `django.contrib.auth` in INSTALLED_APPS, there is no user model, and
    ///   the value is None.
    #[getter]
    fn user<'py>(&self, py: Python<'py>) -> PyResult<Py<PyAny>> {
        match &self.user {
            Some(user) => Ok(user.clone_ref(py)),
            None => self
                .anonymous_user
                .get_or_try_init(py, || {
                    NEW_ANONYMOUS_USER
                        .get_or_try_init(py, || {
                            Ok::<_, PyErr>(
                                py.import("django_bolt.auth.anonymous")?
                                    .getattr("new_anonymous_user")?
                                    .unbind(),
                            )
                        })?
                        .call0(py)
                })
                .map(|user| user.clone_ref(py)),
        }
    }

    /// True when Bolt auth, a middleware or the app set `request.user`.
    /// Bolt's Django adapter reads it. It does not make the anonymous user.
    #[getter]
    fn _has_user(&self) -> bool {
        self.user.is_some()
    }

    /// Set the user object (called by Django middleware via DjangoMiddlewareStack).
    ///
    /// This allows Django's AuthenticationMiddleware to set request.user
    /// just like in standard Django.
    #[setter]
    fn set_user(&mut self, value: Py<PyAny>) {
        self.user = Some(value);
    }

    /// Get headers as a dict for middleware access.
    /// Example:
    ///     auth_header = request.headers.get("authorization")
    #[getter]
    #[inline]
    fn headers<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        Self::dict_or_empty(&self.headers, py)
    }

    /// Get cookies as a dict for middleware access.
    /// Example:
    ///     session_id = request.cookies.get("session_id")
    #[getter]
    #[inline]
    fn cookies<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        Self::dict_or_empty(&self.cookies, py)
    }

    /// Get the cookie strings as they arrived, in a new dict.
    ///
    /// A typed cookie parameter holds its converted value in `cookies`. Django
    /// middleware reads `HttpRequest.COOKIES` as strings, so the adapter uses
    /// this dict. The dict is new on each call, so middleware can change it.
    #[getter]
    fn raw_cookies<'py>(&self, py: Python<'py>) -> PyResult<Py<PyDict>> {
        match &self.raw_cookies {
            Some(raw) => {
                let dict = PyDict::new(py);
                for (name, value) in raw {
                    dict.set_item(name, value)?;
                }
                Ok(dict.unbind())
            }
            None => match &self.cookies {
                Some(cookies) => Ok(cookies.bind(py).copy()?.unbind()),
                None => Ok(PyDict::new(py).unbind()),
            },
        }
    }

    /// Get query params as a dict for middleware access.
    /// Example:
    ///     page = request.query.get("page", 1)  # Returns int directly
    #[getter]
    #[inline]
    fn query<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        Self::dict_or_empty(&self.query_params, py)
    }

    /// Get path params as a dict.
    /// Values are pre-typed by Rust (int, float, bool, str).
    ///
    /// Example:
    ///     id_ = request.params.get("id", 1)
    #[getter]
    #[inline]
    fn params<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        Self::dict_or_empty(&self.path_params, py)
    }

    /// The answer of Rust for this request, or None. It has no setter, so
    /// middleware cannot remove it and make the handler run.
    #[getter(_rust_answer)]
    #[inline]
    fn rust_answer(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.rust_answer.as_ref().map(|answer| answer.clone_ref(py))
    }

    /// Get the state dict for middleware to store arbitrary data.
    ///
    /// This follows the Starlette pattern where middleware can store
    /// request-scoped data that persists through the request lifecycle.
    ///
    /// Example:
    ///     request.state["request_id"] = "abc123"
    ///     request.state["tenant"] = tenant_obj
    #[getter]
    #[inline]
    fn state<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        self.get_or_init_state(py)
    }

    /// Internal: get or lazily create the state dict (OnceLock - zero cost when never accessed).
    #[inline]
    fn get_or_init_state(&self, py: Python<'_>) -> Py<PyDict> {
        if let Some(s) = self.state.get() {
            return s.clone_ref(py);
        }
        let new_dict = PyDict::new(py).unbind();
        // OnceLock::set returns Err if already set (harmless race — each request owns its object)
        match self.state.set(new_dict.clone_ref(py)) {
            Ok(()) => new_dict,
            Err(_) => self.state.get().unwrap().clone_ref(py),
        }
    }

    /// Get form data as a dict for parameter access.
    /// Values are pre-typed by Rust (int, float, bool, str).
    ///
    /// Example:
    ///     username = request.form.get("username")
    ///     age = request.form.get("age")  # Returns int directly
    #[getter]
    #[inline]
    fn form<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        match &self.form_map {
            Some(d) => d.clone_ref(py),
            None => PyDict::new(py).unbind(),
        }
    }

    /// Get files as a dict for file access.
    /// Each file entry contains: filename, content, content_type, size, temp_path (if spooled to disk).
    ///
    /// Example:
    ///     avatar = request.files.get("avatar")  # {"filename": "photo.jpg", ...}
    #[getter]
    #[inline]
    fn files<'py>(&self, py: Python<'py>) -> Py<PyDict> {
        match &self.files_map {
            Some(d) => d.clone_ref(py),
            None => PyDict::new(py).unbind(),
        }
    }

    /// Get META dict for Django template compatibility.
    ///
    /// This provides a Django HttpRequest-compatible META dict containing:
    /// - REQUEST_METHOD: HTTP method
    /// - PATH_INFO: Request path without the script name
    /// - SCRIPT_NAME: `FORCE_SCRIPT_NAME`, or empty
    /// - QUERY_STRING: Query string
    /// - HTTP_*: Headers converted to META format (e.g., host -> HTTP_HOST)
    /// - CONTENT_TYPE: Content-Type header (without HTTP_ prefix)
    /// - CONTENT_LENGTH: Content-Length header (without HTTP_ prefix)
    ///
    /// The dict is lazily built on first access and cached for subsequent accesses.
    /// This ensures zero overhead for API handlers that don't use templates.
    ///
    /// Example:
    ///     method = request.META.get("REQUEST_METHOD")  # "GET"
    ///     host = request.META.get("HTTP_HOST")  # "example.com"
    #[getter]
    #[allow(non_snake_case)]
    fn META<'py>(&self, py: Python<'py>) -> PyResult<Py<PyDict>> {
        // If Django middleware synced a META dict into request.state, reuse it.
        // This keeps template-time CSRF token generation aligned with middleware validation.
        let state_py = self.get_or_init_state(py);
        let state_dict = state_py.bind(py);
        if let Some(state_meta) = state_dict.get_item("META")?
            && let Ok(state_meta_dict) = state_meta.cast::<PyDict>()
        {
            let meta_unbind = state_meta_dict.clone().unbind();
            let _ = self.meta_cache.set(meta_unbind.clone_ref(py));
            return Ok(meta_unbind);
        }

        // Return cached if already built (zero-overhead check)
        if let Some(meta) = self.meta_cache.get() {
            return Ok(meta.clone_ref(py));
        }

        // Build META dict only on first access
        let meta = PyDict::new(py);

        // Standard META keys (Django HttpRequest compatible)
        meta.set_item("REQUEST_METHOD", self.method.as_ref())?;
        meta.set_item("PATH_INFO", self.path_info_str())?;

        // QUERY_STRING is still encoded, as in Django. A decoded `&` or `=`
        // would change the parameters that Django middleware parses from it.
        meta.set_item("QUERY_STRING", &self.query_string)?;

        // Server info from Actix's connection_info() - handles IPv6 and proxies correctly
        // conn_host may include port: "example.com:8080" or "[::1]:8080"
        let (server_name, server_port) = parse_host_port(&self.conn_host, self.conn_scheme);
        meta.set_item("SERVER_NAME", server_name)?;
        meta.set_item("SERVER_PORT", server_port.to_string())?;
        meta.set_item("SERVER_PROTOCOL", "HTTP/1.1")?;
        // The scheme of the connection or of a trusted proxy, under the WSGI
        // key. The Django request of a Django middleware reads it, as
        // `WSGIRequest` does. `SECURE_PROXY_SSL_HEADER` applies on top of it.
        meta.set_item("wsgi.url_scheme", self.resolved_scheme())?;

        // REMOTE_ADDR comes from `middleware::client_ip::resolve`.
        let remote_addr = self
            .conn_remote_addr
            .map(|address| address.to_string())
            .unwrap_or_else(|| "127.0.0.1".to_string());
        meta.set_item("REMOTE_ADDR", &remote_addr)?;
        meta.set_item("REMOTE_HOST", &remote_addr)?;

        // As Django's WSGIRequest: `FORCE_SCRIPT_NAME` as the setting gives it.
        meta.set_item("SCRIPT_NAME", self.script_name.as_deref().unwrap_or(""))?;

        // Convert headers to HTTP_* format
        // Header keys are already lowercase (normalized by http crate)
        // A typed header holds its converted value in `headers`, so META
        // reads the original strings when Rust kept them.
        let set_header = |name: &str, value: &str| -> PyResult<()> {
            match meta_header_key(name) {
                Some(meta_key) => meta.set_item(meta_key, value),
                None => Ok(()),
            }
        };
        if let Some(raw) = &self.raw_headers {
            for (name, value) in raw {
                set_header(name, value)?;
            }
        } else if let Some(headers_py) = &self.headers {
            for (key, value) in headers_py.bind(py).iter() {
                if let (Ok(k), Ok(v)) = (key.extract::<String>(), value.extract::<String>()) {
                    set_header(&k, &v)?;
                }
            }
        }

        // Cache and return
        let meta_unbind = meta.unbind();
        let _ = self.meta_cache.set(meta_unbind.clone_ref(py));
        Ok(meta_unbind)
    }

    /// Get the async user loader (Django-style).
    ///
    /// Returns the async user callable set by Django's AuthenticationMiddleware.
    /// Use this in async handlers to load the user without blocking:
    ///
    /// ```text
    /// user = await request.auser()
    /// ```
    ///
    /// This follows Django's pattern where `request.auser` is an async callable
    /// that loads the user from the database asynchronously.
    ///
    /// Returns:
    ///     Async callable that returns the user when awaited.
    ///     Otherwise, returns a callable that gives the user of `request.user`.
    ///     It loads a lazy Bolt user without blocking the event loop.
    #[getter]
    fn auser<'py>(&self, py: Python<'py>) -> PyResult<Py<PyAny>> {
        // Get "auser" from state dict (set by Django middleware adapter)
        let state_py = self.get_or_init_state(py);
        let state_dict = state_py.bind(py);
        match state_dict.get_item("auser") {
            Ok(Some(auser)) => Ok(auser.unbind()),
            _ => {
                // Share the user of `request.user` when no middleware provides an async getter.
                let user_loader = py.import("django_bolt.auth.user_loader")?;
                let aload_bolt_user = user_loader.getattr("aload_bolt_user")?;
                let partial = py.import("functools")?.getattr("partial")?;
                Ok(partial.call1((aload_bolt_user, self.user(py)?))?.unbind())
            }
        }
    }

    /// Set the async user loader (Django-style).
    ///
    /// This allows Django's alogin()/alogout() functions to set request.auser
    /// just like in standard Django.
    #[setter]
    fn set_auser(&mut self, py: Python<'_>, value: Py<PyAny>) -> PyResult<()> {
        let state_py = self.get_or_init_state(py);
        state_py.bind(py).set_item("auser", value)?;
        Ok(())
    }

    /// Get the full path with query string (Django-compatible).
    ///
    /// Example:
    ///     /users?page=2&limit=10
    ///
    /// This matches Django's HttpRequest.get_full_path() method.
    /// The query stays encoded, as the client sent it.
    fn get_full_path(&self) -> String {
        if self.query_string.is_empty() {
            self.path.clone()
        } else {
            format!("{}?{}", self.path, self.query_string)
        }
    }

    /// Build absolute URI (Django-compatible).
    ///
    /// Example:
    ///     http://example.com/users?page=2
    ///
    /// Django's HttpRequest.build_absolute_uri() builds the URL, in
    /// `django_bolt._absolute_uri`. Django joins the location. When it builds
    /// the URL from the request host, a host outside `ALLOWED_HOSTS` raises
    /// `DisallowedHost`. An absolute location comes back with no host check.
    /// The resolved scheme is the scheme, unless `SECURE_PROXY_SSL_HEADER`
    /// applies.
    #[pyo3(signature = (location=None))]
    fn build_absolute_uri(&self, py: Python<'_>, location: Option<&str>) -> PyResult<String> {
        let scheme = self.resolved_scheme();
        py.import("django_bolt._absolute_uri")?
            .getattr("build_absolute_uri")?
            .call1((
                self.META(py)?,
                &self.path,
                self.get_full_path(),
                scheme,
                location,
            ))?
            .extract()
    }

    /// The scheme of the request: "http" or "https" (Django-compatible).
    ///
    /// It is the scheme of `build_absolute_uri()`: the resolved scheme, unless
    /// `SECURE_PROXY_SSL_HEADER` applies. Django's `HttpRequest.scheme` gives
    /// it, in `django_bolt._absolute_uri`. Nothing runs before the first read.
    #[getter]
    fn scheme(&self, py: Python<'_>) -> PyResult<String> {
        py.import("django_bolt._absolute_uri")?
            .getattr("scheme")?
            .call1((self.META(py)?, self.resolved_scheme()))?
            .extract()
    }

    /// True when `scheme` is "https" (Django-compatible).
    fn is_secure(&self, py: Python<'_>) -> PyResult<bool> {
        Ok(self.scheme(py)? == "https")
    }

    #[pyo3(signature = (key, /, default=None))]
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        default: Option<Py<PyAny>>,
    ) -> PyResult<Py<PyAny>> {
        Ok(match key {
            "method" => PyString::new(py, &self.method).into_any().unbind(),
            "path" => PyString::new(py, &self.path).into_any().unbind(),
            "body" => self.body_bytes(py)?,
            "params" => match &self.path_params {
                Some(d) => d.clone_ref(py).into_any(),
                None => PyDict::new(py).into_any().unbind(),
            },
            "query" => Self::dict_or_empty(&self.query_params, py).into_any(),
            "headers" => Self::dict_or_empty(&self.headers, py).into_any(),
            "cookies" => Self::dict_or_empty(&self.cookies, py).into_any(),
            "state" => self.get_or_init_state(py).into_any(),
            "auth" | "context" => match &self.context {
                Some(ctx) => ctx.clone_ref(py).into_any(),
                None => default.unwrap_or_else(|| py.None()),
            },
            _ => default.unwrap_or_else(|| py.None()),
        })
    }

    fn __getitem__<'py>(&self, py: Python<'py>, key: &str) -> PyResult<Py<PyAny>> {
        match key {
            "method" => Ok(PyString::new(py, &self.method).into_any().unbind()),
            "path" => Ok(PyString::new(py, &self.path).into_any().unbind()),
            "body" => self.body_bytes(py),
            "params" => Ok(match &self.path_params {
                Some(d) => d.clone_ref(py).into_any(),
                None => PyDict::new(py).into_any().unbind(),
            }),
            "query" => Ok(Self::dict_or_empty(&self.query_params, py).into_any()),
            "headers" => Ok(Self::dict_or_empty(&self.headers, py).into_any()),
            "cookies" => Ok(Self::dict_or_empty(&self.cookies, py).into_any()),
            "state" => Ok(self.get_or_init_state(py).into_any()),
            "context" => Ok(match &self.context {
                Some(ctx) => ctx.clone_ref(py).into_any(),
                None => py.None(),
            }),
            _ => Err(pyo3::exceptions::PyKeyError::new_err(key.to_string())),
        }
    }

    #[pyo3(signature = (key, /, default=None))]
    fn setdefault<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        default: Option<Py<PyAny>>,
    ) -> PyResult<Py<PyAny>> {
        if key == "state" {
            return Ok(self.get_or_init_state(py).into_any());
        }
        self.get(py, key, default)
    }

    fn __setitem__(&mut self, key: &str, value: Py<PyAny>) -> PyResult<()> {
        match key {
            "user" => {
                // Allow Python's _dispatch to set LazyUser proxy (loads user on first access)
                self.user = Some(value);
                Ok(())
            }
            _ => Err(pyo3::exceptions::PyKeyError::new_err(key.to_string())),
        }
    }

    /// Get unknown attributes from state dict.
    ///
    /// This enables Django middleware to read arbitrary attributes on the request
    /// object (e.g., request._messages) which are stored in the state dict.
    /// Note: __getattr__ is only called when attribute is NOT found via normal lookup.
    ///
    /// Example:
    ///     messages = request._messages  # Reads from state["_messages"]
    fn __getattr__(&self, py: Python<'_>, name: &str) -> PyResult<Py<PyAny>> {
        let state_py = self.get_or_init_state(py);
        let state_dict = state_py.bind(py);
        match state_dict.get_item(name)? {
            Some(value) => Ok(value.unbind()),
            None => Err(pyo3::exceptions::PyAttributeError::new_err(format!(
                "'Request' object has no attribute '{}'",
                name
            ))),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_path_puts_the_script_name_without_its_trailing_slash_first() {
        assert_eq!(
            client_path(Some("/myapp"), "/items/1".into()),
            "/myapp/items/1"
        );
        assert_eq!(
            client_path(Some("/myapp/"), "/items/1".into()),
            "/myapp/items/1"
        );
        assert_eq!(client_path(Some("/a/b//"), "/".into()), "/a/b/");
    }

    /// The META keys of `lines`, as the META getter sets them: a later line
    /// of a key replaces an earlier one.
    fn meta_of<'a>(
        lines: impl IntoIterator<Item = (&'a str, &'a str)>,
    ) -> AHashMap<String, String> {
        let mut meta = AHashMap::new();
        for (name, value) in lines {
            if let Some(key) = meta_header_key(name) {
                meta.insert(key.into_owned(), value.to_owned());
            }
        }
        meta
    }

    #[test]
    fn a_header_name_with_an_underscore_has_no_meta_key() {
        assert_eq!(meta_header_key("x_forwarded_for"), None);
        assert_eq!(meta_header_key("content_length"), None);
        assert_eq!(
            meta_header_key("x-forwarded-for").as_deref(),
            Some("HTTP_X_FORWARDED_FOR")
        );
        assert_eq!(
            meta_header_key("content-type").as_deref(),
            Some("CONTENT_TYPE")
        );
        // The first line or the last line: the proxy value stays.
        for lines in [
            [
                ("x-forwarded-for", "10.0.0.1"),
                ("x_forwarded_for", "6.6.6.6"),
            ],
            [
                ("x_forwarded_for", "6.6.6.6"),
                ("x-forwarded-for", "10.0.0.1"),
            ],
        ] {
            assert_eq!(meta_of(lines)["HTTP_X_FORWARDED_FOR"], "10.0.0.1");
        }
    }

    proptest::proptest! {
        /// A name with `_` never changes the value of a META key: the META of
        /// all lines is the META of the lines with no `_` in the name.
        #[test]
        fn a_name_with_an_underscore_never_changes_meta(
            lines in proptest::collection::vec(("[a-c_-]{1,4}", "[a-z0-9]{0,3}"), 0..12),
        ) {
            let all = meta_of(lines.iter().map(|(n, v)| (n.as_str(), v.as_str())));
            let hyphen_only = meta_of(
                lines
                    .iter()
                    .filter(|(name, _)| !name.contains('_'))
                    .map(|(n, v)| (n.as_str(), v.as_str())),
            );
            proptest::prop_assert_eq!(all, hyphen_only);
        }
    }

    #[test]
    fn client_path_keeps_the_path_info_without_a_script_name() {
        assert_eq!(client_path(None, "/items/1".into()), "/items/1");
        assert_eq!(client_path(Some(""), "/items/1".into()), "/items/1");
        assert_eq!(client_path(Some("/"), "/items/1".into()), "/items/1");
    }
}
