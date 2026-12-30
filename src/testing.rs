//! In-process test server for the Python `TestClient`.
//!
//! Each request runs through `handler::handle_request`, the handler of `runbolt`.
//! The Actix app has the same middleware, CORS, compression and file scopes.
//! The request runs on a test worker thread, set up as an Actix worker of the
//! server. Each test app has its own routes, metadata and mounts, so tests do
//! not share state.

use actix_web::dev::Service;
use actix_web::http::header::HeaderValue;
use actix_web::{App, test, web};
use ahash::AHashMap;
use bytes::Bytes;
use dashmap::DashMap;
use once_cell::sync::OnceCell;
use parking_lot::RwLock;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use bolt_asgi::asgi_mounts::validate_and_sort_asgi_mounts;
use bolt_core::cookies::last_cookie_pairs;
use bolt_core::metadata::{RateLimitKey, RouteMetadata, RouteMetadataStore};
use bolt_core::middleware::compression::CompressionMiddleware;
use bolt_core::middleware::cors::CorsMiddleware;
use bolt_core::middleware::rate_limit::RateLimiters;
use bolt_core::request::client_path;
use bolt_core::router::{QuerySentLens, Router, normalize_request_path};
use bolt_core::state::{
    AppState, AsgiMount, ScopeConfig, ServeDir, ServeMode, TASK_LOCALS,
    find_websocket_mount_in_slice,
};
use bolt_core::static_files::load_finder_roots;
use bolt_websocket::WebSocketRouter;
use bolt_websocket::handler::build_asgi_scope_from_parts;

use crate::server::{ServerConfig, configure_file_scopes, inject_global_cors, static_scope_prefix};
use bolt_core::request_pipeline::{
    EMPTY_TYPES, insert_header_line, query_sequences, set_declared_item, set_param_item,
    set_query_item, set_query_sequences,
};
use bolt_core::type_coercion::TypeHints;

static ASYNC_RUNTIME_INITIALIZED: std::sync::Once = std::sync::Once::new();

/// Initialize the tokio runtime, asyncio event loop, and TASK_LOCALS once
/// for the test environment (required for SSE/streaming and ASGI mounts).
fn ensure_task_locals_initialized() {
    use std::sync::mpsc;

    ASYNC_RUNTIME_INITIALIZED.call_once(|| {
        let mut runtime_builder = tokio::runtime::Builder::new_multi_thread();
        runtime_builder.enable_all();
        pyo3_async_runtimes::tokio::init(runtime_builder);

        let (tx, rx) = mpsc::channel();

        let loop_obj_opt: Option<Py<PyAny>> = Python::attach(|py| {
            let asyncio = match py.import("asyncio") {
                Ok(m) => m,
                Err(_) => return None,
            };

            let event_loop = match asyncio.call_method0("new_event_loop") {
                Ok(ev) => ev,
                Err(_) => return None,
            };

            match pyo3_async_runtimes::TaskLocals::new(event_loop.clone()).copy_context(py) {
                Ok(locals) => {
                    let _ = TASK_LOCALS.set(locals);
                    Some(event_loop.unbind())
                }
                Err(_) => None,
            }
        });

        if let Some(loop_obj) = loop_obj_opt {
            std::thread::spawn(move || {
                Python::attach(|py| {
                    let asyncio = match py.import("asyncio") {
                        Ok(m) => m,
                        Err(_) => {
                            let _ = tx.send(());
                            return;
                        }
                    };
                    let ev = loop_obj.bind(py);
                    let _ = asyncio.call_method1("set_event_loop", (ev.as_any(),));
                    let _ = tx.send(());
                    let _ = ev.call_method0("run_forever");
                });
            });

            // Release the GIL so the background thread can acquire it and
            // enter run_forever().
            Python::attach(|py| {
                py.detach(move || {
                    let _ = rx.recv_timeout(std::time::Duration::from_secs(5));
                    std::thread::sleep(std::time::Duration::from_millis(10));
                });
            });
        }
    });
}

/// A request for a test worker: it builds the request future on the worker thread.
type TestJob = Box<dyn FnOnce() -> std::pin::Pin<Box<dyn std::future::Future<Output = ()>>> + Send>;

static TEST_WORKERS: OnceCell<Vec<tokio::sync::mpsc::UnboundedSender<TestJob>>> = OnceCell::new();
static NEXT_TEST_WORKER: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

/// The worker threads of the test server, started on first use.
///
/// Each one is set up as an Actix worker of `runbolt`: a current-thread Tokio
/// runtime with a `LocalSet`, a pinned Python thread state, and its own bound
/// `WorkerLoop`. Thus a handler runs as on the server, and never on the thread
/// of the test: its context variables and thread-locals stay out of the test.
/// There are at least four, so concurrent test requests can run in parallel.
fn test_workers() -> &'static [tokio::sync::mpsc::UnboundedSender<TestJob>] {
    TEST_WORKERS.get_or_init(|| {
        let count = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .max(4);
        (0..count)
            .map(|index| {
                let (sender, mut receiver) = tokio::sync::mpsc::unbounded_channel::<TestJob>();
                std::thread::Builder::new()
                    .name(format!("bolt-test-worker-{index}"))
                    .spawn(move || {
                        bolt_core::state::pin_python_thread_state();
                        let runtime = tokio::runtime::Builder::new_current_thread()
                            .enable_all()
                            .build()
                            .expect("failed to build a test worker runtime");
                        let local = tokio::task::LocalSet::new();
                        local.block_on(&runtime, async move {
                            Python::attach(bolt_loop::bind_thread_loop).unwrap_or_else(|e| {
                                panic!("failed to create the test worker asyncio loop: {e}")
                            });
                            while let Some(job) = receiver.recv().await {
                                tokio::task::spawn_local(job());
                            }
                        });
                    })
                    .expect("failed to start a test worker thread");
                sender
            })
            .collect()
    })
}

thread_local! {
    /// The test worker of the calling thread, picked on its first request.
    static TEST_WORKER_INDEX: std::cell::Cell<Option<usize>> = const { std::cell::Cell::new(None) };
}

/// Send a request to the test worker of the calling thread.
///
/// A thread keeps its worker, as a keep-alive connection keeps its Actix
/// worker: consecutive requests of a test run on one worker thread. Requests
/// from other threads go to other workers, so they can run in parallel.
fn submit_test_job(job: TestJob) -> PyResult<()> {
    let workers = test_workers();
    let index = TEST_WORKER_INDEX.with(|slot| match slot.get() {
        Some(index) => index,
        None => {
            let index = NEXT_TEST_WORKER.fetch_add(1, Ordering::Relaxed) % workers.len();
            slot.set(Some(index));
            index
        }
    });
    workers[index]
        .send(job)
        .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("the test worker stopped"))
}

/// Close the Django connections of each test worker, and wait until they are
/// closed. A test client calls this at exit: a new `runbolt` process starts
/// with no connections, so a connection that a test broke must not stay.
#[pyfunction]
pub fn close_test_worker_connections(py: Python<'_>) -> PyResult<()> {
    let Some(workers) = TEST_WORKERS.get() else {
        return Ok(());
    };
    let (done_tx, done_rx) = std::sync::mpsc::channel::<()>();
    for worker in workers {
        let done_tx = done_tx.clone();
        let job: TestJob = Box::new(move || {
            Box::pin(async move {
                Python::attach(|py| {
                    let closed = py
                        .import("django_bolt.concurrency")
                        .and_then(|module| module.call_method0("close_lane_connections"));
                    if let Err(err) = closed {
                        err.print(py);
                    }
                });
                drop(done_tx);
            })
        });
        if worker.send(job).is_err() {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "the test worker stopped",
            ));
        }
    }
    drop(done_tx);
    // The channel closes after the last worker dropped its sender.
    py.detach(move || while done_rx.recv().is_ok() {});
    Ok(())
}

/// Give the loop of this test worker the default pool of now.
///
/// The loop lives as long as the process. A test can replace the default pool
/// and shut it down later, so the loop must not keep the pool of an earlier
/// test. `runbolt` never replaces the pool, so its loops keep their first pool.
fn refresh_default_executor(py: Python<'_>) -> PyResult<()> {
    let pool = py
        .import("django_bolt.concurrency")?
        .call_method0("_get_default_executor")?;
    bolt_loop::current_loop(py)?
        .loop_obj()
        .bind(py)
        .setattr("_default_executor", pool)
}

/// The peer address of each test request: a client on the loopback interface.
const TEST_PEER_ADDR: std::net::SocketAddr =
    std::net::SocketAddr::new(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST), 50000);

/// Test application state stored per instance
pub struct TestAppState {
    pub router: Arc<Router>,
    pub websocket_router: Arc<WebSocketRouter>,
    pub asgi_mounts: Arc<Vec<AsgiMount>>,
    pub mcp_mounts: Arc<Vec<bolt_mcp::McpMount>>,
    pub route_metadata: Arc<RouteMetadataStore>,
    pub dispatch: Py<PyAny>,
    /// The Django settings, read by the same function as `runbolt`.
    pub config: ServerConfig,
    /// Global compression config (mirrors production server). Drives the
    /// streaming-compression codec selection in `handler.rs`.
    pub global_compression_config: Option<Arc<bolt_core::metadata::CompressionConfig>>,
    /// The rate-limit buckets of this app. See `create_test_app`.
    pub rate_limiters: Arc<RateLimiters>,
    /// The error renderer of the API, as `start_server` gets it.
    pub error_renderer: Option<Py<PyAny>>,
    /// See `AppState::error_renderer_awaits`.
    pub error_renderer_awaits: bool,
}

/// Rate-limit buckets that several test apps share. The WebSocket test client
/// keeps one for each API. A test app reads `BOLT_RATE_LIMIT_IPV6_PREFIX`, and
/// gets the buckets for that prefix. Thus a new prefix gives new buckets, as a
/// restart of the server does.
#[pyclass(frozen, name = "TestRateLimiters", module = "django_bolt._core")]
#[derive(Default)]
pub struct TestRateLimiters(parking_lot::Mutex<Vec<Arc<RateLimiters>>>);

impl TestRateLimiters {
    /// The buckets for `ipv6_prefix`.
    fn for_prefix(&self, ipv6_prefix: u8) -> Arc<RateLimiters> {
        let mut sets = self.0.lock();
        if let Some(set) = sets.iter().find(|set| set.ipv6_prefix() == ipv6_prefix) {
            return Arc::clone(set);
        }
        let set = Arc::new(RateLimiters::new(ipv6_prefix));
        sets.push(Arc::clone(&set));
        set
    }
}

#[pymethods]
impl TestRateLimiters {
    #[new]
    fn new() -> Self {
        Self::default()
    }
}

/// Registry for test app instances
static TEST_REGISTRY: OnceCell<DashMap<u64, Arc<RwLock<TestAppState>>>> = OnceCell::new();
static TEST_ID_GEN: AtomicU64 = AtomicU64::new(1);

fn registry() -> &'static DashMap<u64, Arc<RwLock<TestAppState>>> {
    TEST_REGISTRY.get_or_init(DashMap::new)
}

/// Return the state of one test app. The registry lock ends before the return.
/// A Python call can run the finalizer of an unclosed TestClient, and that
/// finalizer removes an app from the registry.
fn test_app(app_id: u64) -> PyResult<Arc<RwLock<TestAppState>>> {
    registry()
        .get(&app_id)
        .map(|entry| Arc::clone(entry.value()))
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("Invalid test app id"))
}

/// Create a test app instance and return its ID.
///
/// The app reads the Django settings with the function that `runbolt` uses.
/// With `read_django_settings=False`, it uses no global CORS, static or media
/// settings. `cors_allowed_origins` and `static_files_config` replace the
/// settings for one test.
///
/// Without `rate_limiters`, the app has its own rate-limit buckets: an HTTP
/// test client starts empty, as a new server does. A WebSocket test client is
/// one connection, so it passes the buckets of its API, and the connections to
/// one API share their buckets, as on a server.
#[pyfunction]
#[pyo3(signature = (dispatch, read_django_settings=true, cors_allowed_origins=None, static_files_config=None, compression_config=None, rate_limiters=None, error_renderer=None))]
#[expect(
    clippy::too_many_arguments,
    reason = "each argument is an optional keyword of the Python test clients"
)]
pub fn create_test_app(
    py: Python<'_>,
    dispatch: Py<PyAny>,
    read_django_settings: bool,
    cors_allowed_origins: Option<Vec<String>>,
    static_files_config: Option<&Bound<'_, PyDict>>,
    compression_config: Option<&Bound<'_, PyDict>>,
    rate_limiters: Option<&Bound<'_, TestRateLimiters>>,
    error_renderer: Option<Py<PyAny>>,
) -> PyResult<u64> {
    if error_renderer.is_some() {
        bolt_core::error::enable_error_info();
    }
    let error_renderer_awaits = bolt_core::error::renderer_awaits(py, error_renderer.as_ref())?;
    crate::logging::install(py)?;
    // Without read_django_settings, the CORS, static and media settings are not
    // read at all, so their warnings do not show either.
    let mut config = ServerConfig::read(py, read_django_settings)?;
    if let Some(origins) = cors_allowed_origins {
        config.set_cors_origins(origins);
    }
    if let Some(static_dict) = static_files_config {
        config.static_files_config = static_scope_from_dict(static_dict, config.debug)?;
    }

    let global_compression_config = match compression_config {
        Some(d) => Some(Arc::new(
            bolt_core::metadata::CompressionConfig::from_python_dict(d.as_any())?,
        )),
        None => None,
    };

    let ipv6_prefix = config.rate_limit_ipv6_prefix;
    let id = TEST_ID_GEN.fetch_add(1, Ordering::Relaxed);
    let app = TestAppState {
        router: Arc::new(Router::new()),
        websocket_router: Arc::new(WebSocketRouter::new()),
        asgi_mounts: Arc::new(Vec::new()),
        mcp_mounts: Arc::new(Vec::new()),
        route_metadata: Arc::new(RouteMetadataStore::default()),
        dispatch: dispatch.clone_ref(py),
        config,
        global_compression_config,
        rate_limiters: match rate_limiters {
            Some(shared) => shared.get().for_prefix(ipv6_prefix),
            None => Arc::new(RateLimiters::new(ipv6_prefix)),
        },
        error_renderer,
        error_renderer_awaits,
    };

    registry().insert(id, Arc::new(RwLock::new(app)));
    Ok(id)
}

/// Build a static scope from an explicit `static_files_config` dict with the
/// keys `url_prefix`, `directories`, `csp_header` and `cache_control`.
fn static_scope_from_dict(
    static_dict: &Bound<'_, PyDict>,
    debug: bool,
) -> PyResult<Option<Arc<ScopeConfig>>> {
    let url_prefix: String = static_dict
        .get_item("url_prefix")?
        .map(|v| v.extract().unwrap_or_default())
        .unwrap_or_else(|| "/static".to_string());
    // The same prefix rules as STATIC_URL in runbolt.
    let Some(url_prefix) = static_scope_prefix(&url_prefix) else {
        return Ok(None);
    };

    let directories: Vec<String> = static_dict
        .get_item("directories")?
        .map(|v| v.extract().unwrap_or_default())
        .unwrap_or_default();

    // Mirror the production hot-path contract: store pre-canonicalized
    // absolute roots so `find_in_directories` never canonicalizes the dir.
    let directories: Vec<ServeDir> = directories
        .iter()
        .filter_map(|dir| Path::new(dir).canonicalize().ok())
        .filter(|p| p.is_dir())
        .map(ServeDir::at_root)
        .collect();

    let csp_header: Option<HeaderValue> = static_dict
        .get_item("csp_header")?
        .and_then(|v| v.extract::<String>().ok())
        .and_then(|s| HeaderValue::from_str(&s).ok());

    let cache_control: Option<HeaderValue> = static_dict
        .get_item("cache_control")?
        .and_then(|v| v.extract::<String>().ok())
        .and_then(|s| HeaderValue::from_str(&s).ok());

    // Mirror production: register when we have real dirs OR in DEBUG (where
    // the staticfiles-finders fallback serves admin/app static).
    if directories.is_empty() && !debug {
        return Ok(None);
    }
    let django_finders = if debug {
        Some(load_finder_roots(static_dict.py())?)
    } else {
        None
    };
    Ok(Some(Arc::new(ScopeConfig {
        url_prefix,
        directories,
        csp_header,
        cache_control,
        mode: ServeMode::Static,
        django_finders,
    })))
}

/// Destroy a test app instance
#[pyfunction]
pub fn destroy_test_app(app_id: u64) -> PyResult<()> {
    registry().remove(&app_id);
    Ok(())
}

/// Register HTTP routes for a test app
#[pyfunction]
#[pyo3(signature = (app_id, routes, native_routes, no_route=None))]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: Python passes each route as one tuple"
)]
pub fn register_test_routes(
    py: Python<'_>,
    app_id: u64,
    routes: Vec<(String, String, usize, Py<PyAny>, Py<PyAny>, Py<PyAny>)>,
    native_routes: Vec<crate::native::NativeRouteSpec>,
    no_route: Option<crate::native::NoRouteSpec>,
) -> PyResult<()> {
    let router = crate::native::build_router(py, routes, native_routes, no_route)?;
    let entry = test_app(app_id)?;
    entry.write().router = Arc::new(router);
    Ok(())
}

/// Register WebSocket routes for a test app
#[pyfunction]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: Python passes each WebSocket route as one tuple"
)]
pub fn register_test_websocket_routes(
    _py: Python<'_>,
    app_id: u64,
    routes: Vec<(String, usize, Py<PyAny>, Option<Py<PyAny>>)>,
) -> PyResult<()> {
    let entry = test_app(app_id)?;

    let mut app = entry.write();

    let mut ws_router = WebSocketRouter::new();
    for (path, handler_id, handler, injector) in routes {
        ws_router.register(&path, handler_id, handler, injector)?;
    }
    app.websocket_router = Arc::new(ws_router);
    Ok(())
}

/// Register HTTP ASGI mounts for a test app.
#[pyfunction]
pub fn register_test_asgi_mounts(
    py: Python<'_>,
    app_id: u64,
    mounts: Vec<(String, Py<PyAny>)>,
) -> PyResult<()> {
    let entry = test_app(app_id)?;

    let mut app = entry.write();
    let asgi_mounts = validate_and_sort_asgi_mounts(py, mounts)?;
    app.asgi_mounts = Arc::new(asgi_mounts);
    Ok(())
}

/// Register MCP mounts for a test app. Same mount-definition dicts as the
/// production `register_mcp_mounts`.
#[pyfunction]
pub fn register_test_mcp_mounts(
    py: Python<'_>,
    app_id: u64,
    mounts: Vec<Py<PyAny>>,
) -> PyResult<()> {
    let mut parsed = Vec::with_capacity(mounts.len());
    for mount in &mounts {
        let dict = mount.bind(py);
        let dict = dict.cast::<PyDict>().map_err(|_| {
            pyo3::exceptions::PyValueError::new_err("MCP mount definition must be a dict")
        })?;
        parsed.push(bolt_mcp::parse_mount(py, dict)?);
    }

    let entry = test_app(app_id)?;
    let mut app = entry.write();
    app.mcp_mounts = Arc::new(parsed);
    Ok(())
}

/// Register middleware metadata for a test app
#[pyfunction]
pub fn register_test_middleware_metadata(
    py: Python<'_>,
    app_id: u64,
    metadata: Vec<(usize, Py<PyAny>)>,
) -> PyResult<()> {
    let entry = test_app(app_id)?;

    let mut app = entry.write();

    let mut parsed_metadata: AHashMap<usize, RouteMetadata> = AHashMap::new();

    for (handler_id, meta) in metadata {
        let py_dict = meta.bind(py).cast::<PyDict>().map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "Route metadata for handler {} must be a dict: {}",
                handler_id, e
            ))
        })?;
        // Propagate parse failures so tests fail loudly instead of the route
        // silently losing its auth/middleware config.
        let route_meta = RouteMetadata::from_python(py_dict, py).map_err(|e| {
            // Keep the error type: a wrong value type stays a TypeError.
            PyErr::from_type(
                e.get_type(py),
                format!(
                    "Failed to parse route metadata for handler {}: {}",
                    handler_id,
                    e.value(py)
                ),
            )
        })?;
        parsed_metadata.insert(handler_id, route_meta);
    }
    inject_global_cors(&mut parsed_metadata, app.config.global_cors_config.as_ref());

    app.route_metadata = Arc::new(RouteMetadataStore::from_map(parsed_metadata));
    Ok(())
}

/// The most headers that actix-http reads in a request head.
const SERVER_MAX_HEADERS: usize = 96;
/// The most bytes that actix-http reads of a request head: 128 KiB.
const SERVER_MAX_HEAD: usize = 131_072;

/// Whether actix-http refuses this request head with 431 and no body.
///
/// `TestRequest` skips the parser of actix-http, so its limits must apply
/// here. The size is the size of the HTTP/1.1 head: the request line, each
/// header line and the empty line. actix-http checks the size of its read
/// buffer, so a real server can accept a head some bytes over 128 KiB.
fn exceeds_server_head_limits(
    method: &str,
    target_len: usize,
    headers: &[(String, String)],
) -> bool {
    let request_line = method.len() + 1 + target_len + " HTTP/1.1\r\n".len();
    let header_lines: usize = headers
        .iter()
        .map(|(name, value)| name.len() + ": ".len() + value.len() + "\r\n".len())
        .sum();
    headers.len() > SERVER_MAX_HEADERS
        || request_line + header_lines + "\r\n".len() > SERVER_MAX_HEAD
}

/// Run one test request through the request pipeline of `runbolt`.
///
/// The request goes to the test worker of the calling thread (see
/// `test_workers`). There, an Actix test service with the production
/// middleware runs it:
/// - the limits of the actix-http parser (`exceeds_server_head_limits`)
/// - MergeSlashes middleware (header size limit, Host, request target)
/// - CorsMiddleware
/// - CompressionMiddleware
/// - handle_request handler
///
/// The calling thread releases the GIL and waits for the response. The
/// result is `(status_code, headers, body, complete)`. Each header value is bytes.
/// `complete` is false when the server would cut the connection in the body.
#[pyfunction]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: TestClient reads (status, headers, body, complete) as one tuple"
)]
pub fn test_request(
    py: Python<'_>,
    app_id: u64,
    method: String,
    path: String,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
    query_string: Option<String>,
) -> PyResult<(u16, Vec<(String, Vec<u8>)>, Vec<u8>, bool)> {
    let target_len = path.len() + query_string.as_ref().map_or(0, |query| query.len() + 1);
    if exceeds_server_head_limits(&method, target_len, &headers) {
        // The answer of actix-http: no body, and the connection closes.
        let headers = vec![
            ("content-length".to_owned(), b"0".to_vec()),
            ("connection".to_owned(), b"close".to_vec()),
        ];
        return Ok((431, headers, Vec::new(), true));
    }
    py.detach(move || {
        // Ensure TASK_LOCALS is initialized for SSE/streaming support
        ensure_task_locals_initialized();

        // Get test app state
        let app_state = test_app(app_id)?;

        // The request runs on a test worker thread, as a request of the server
        // runs on an Actix worker. The handler never runs on the thread of the test.
        let (done_tx, done_rx) = std::sync::mpsc::channel();
        let job: TestJob = Box::new(move || {
            Box::pin(async move {
                let result: PyResult<(u16, Vec<(String, Vec<u8>)>, Vec<u8>, bool)> = async move {
                    Python::attach(refresh_default_executor)?;

                    // Read test app state
                    let (
                        router,
                        route_metadata,
                        asgi_mounts,
                        mcp_mounts,
                        dispatch,
                        config,
                        compression,
                        rate_limiters,
                        error_renderer,
                        error_renderer_awaits,
                    ) = {
                        let state = app_state.read();
                        let (dispatch, error_renderer) = Python::attach(|py| {
                            (
                                state.dispatch.clone_ref(py),
                                state.error_renderer.as_ref().map(|r| r.clone_ref(py)),
                            )
                        });
                        (
                            state.router.clone(),
                            state.route_metadata.clone(),
                            state.asgi_mounts.clone(),
                            state.mcp_mounts.clone(),
                            dispatch,
                            state.config.clone(),
                            state.global_compression_config.clone(),
                            state.rate_limiters.clone(),
                            error_renderer,
                            state.error_renderer_awaits,
                        )
                    };
                    let max_payload_size = config.max_payload_size;

                    // Build AppState matching production
                    // Include router and route_metadata so CorsMiddleware can find route-level CORS config
                    let app_state_arc = Arc::new(AppState {
                        dispatch,
                        debug: config.debug,
                        max_payload_size,
                        max_param_length: config.max_param_length,
                        asgi_mount_timeout: config.asgi_mount_timeout,
                        native_route_timeout: config.native_route_timeout,
                        body_stream_timeout: config.body_stream_timeout,
                        stream_config: config.stream_config,
                        global_cors_config: config.global_cors_config,
                        global_compression_config: compression,
                        trusted_proxies: config.trusted_proxies,
                        rate_limiters,
                        router: router.clone(),
                        route_metadata: route_metadata.clone(),
                        asgi_mounts: asgi_mounts.clone(),
                        extensions: {
                            let mut ext = http::Extensions::new();
                            ext.insert(config.ws_config);
                            ext.insert(mcp_mounts.clone());
                            ext
                        },
                        static_files_config: config.static_files_config,
                        media_files_config: config.media_files_config,
                        access_loggers: Vec::new(),
                        error_renderer,
                        error_renderer_awaits,
                        script_name: config.script_name,
                    });

                    // Create Actix test service with production middleware stack
                    // Use MergeOnly for NormalizePath (only normalizes // -> /)
                    // Trailing slash handling is done via Starlette-style redirect in handler
                    let app = test::init_service(
                        App::new()
                            .app_data(web::Data::new(app_state_arc.clone()))
                            .app_data(web::PayloadConfig::new(max_payload_size))
                            .wrap(crate::normalize::MergeSlashes::new(config.max_header_size))
                            .wrap(CorsMiddleware::new())
                            .wrap(CompressionMiddleware::new())
                            .configure(|cfg| configure_file_scopes(cfg, &app_state_arc))
                            // The production request pipeline, with this app's state.
                            .default_service(web::to(crate::handler::handle_request::<false>)),
                    )
                    .await;

                    // Build full URI
                    let uri = if let Some(qs) = query_string {
                        format!("{}?{}", path, qs)
                    } else {
                        path.clone()
                    };

                    // `TestRequest::with_uri` panics on an invalid URI. Check it first.
                    if let Err(e) = actix_web::http::Uri::try_from(uri.as_str()) {
                        return Err(pyo3::exceptions::PyValueError::new_err(format!(
                            "Invalid request URI {uri:?}: {e}"
                        )));
                    }
                    // A real client has a peer address. Without one, client-IP rate
                    // limits and BOLT_TRUSTED_PROXIES cannot work as in production.
                    let mut req = test::TestRequest::with_uri(&uri).peer_addr(TEST_PEER_ADDR);

                    // Set method
                    let method_upper = method.to_uppercase();
                    req = match method_upper.as_str() {
                        "GET" => req.method(actix_web::http::Method::GET),
                        "POST" => req.method(actix_web::http::Method::POST),
                        "PUT" => req.method(actix_web::http::Method::PUT),
                        "PATCH" => req.method(actix_web::http::Method::PATCH),
                        "DELETE" => req.method(actix_web::http::Method::DELETE),
                        "OPTIONS" => req.method(actix_web::http::Method::OPTIONS),
                        "HEAD" => req.method(actix_web::http::Method::HEAD),
                        // QUERY is a supported method but has no actix constant.
                        "QUERY" => req.method(
                            actix_web::http::Method::from_bytes(b"QUERY")
                                .expect("QUERY is a valid HTTP method token"),
                        ),
                        // Reject anything that isn't a supported method instead of
                        // silently defaulting to GET, which would hide typos in tests.
                        other => {
                            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                                "Unsupported HTTP method {other:?}"
                            )));
                        }
                    };

                    // Append, so a repeated header keeps each value as on the wire.
                    for (name, value) in headers {
                        req = req.append_header((name, value));
                    }

                    // Set body
                    if !body.is_empty() {
                        req = req.set_payload(Bytes::from(body));
                    }

                    // Execute request
                    let request = req.to_request();
                    let response = app.call(request).await.map_err(|e| {
                        pyo3::exceptions::PyRuntimeError::new_err(format!(
                            "Service call failed: {}",
                            e
                        ))
                    })?;

                    // Extract response
                    let status = response.status().as_u16();

                    // The bytes of each value, as a real client gets them. httpx
                    // decodes them, also a value that is not ASCII.
                    let resp_headers: Vec<(String, Vec<u8>)> = response
                        .headers()
                        .iter()
                        .map(|(k, v)| (k.as_str().to_string(), v.as_bytes().to_vec()))
                        .collect();

                    let resp_body = test::try_read_body(response).await;
                    let complete = resp_body.is_ok();

                    Ok((
                        status,
                        resp_headers,
                        resp_body.map(|body| body.to_vec()).unwrap_or_default(),
                        complete,
                    ))
                }
                .await;
                let _ = done_tx.send(result);
            })
        });
        submit_test_job(job)?;
        done_rx.recv().map_err(|_| {
            pyo3::exceptions::PyRuntimeError::new_err("the test worker dropped the request")
        })?
    })
}

/// The target as a browser sends it: a space, a control character and a byte
/// that is not ASCII are percent-encoded.
///
/// A test gives the path and the query string as text. The route gets them
/// as they are.
fn client_encoded(target: &str) -> std::borrow::Cow<'_, str> {
    use std::fmt::Write;

    if target.bytes().all(|byte| byte.is_ascii_graphic()) {
        return std::borrow::Cow::Borrowed(target);
    }
    let mut encoded = String::with_capacity(target.len() + 16);
    for byte in target.bytes() {
        if byte.is_ascii_graphic() {
            encoded.push(char::from(byte));
        } else {
            let _ = write!(encoded, "%{byte:02X}");
        }
    }
    std::borrow::Cow::Owned(encoded)
}

/// The status of the server for a handshake head that fails the checks before
/// routing, or None when the head passes.
///
/// The checks are the limits of actix-http and the checks of the entry
/// middleware (`normalize::check_request_head`). An absolute-form target that
/// passes gives its path in `path`, as the server routes by the path.
fn rejected_handshake_head(
    path: &mut String,
    headers: &[(String, String)],
    query_string: Option<&str>,
    max_header_size: Option<usize>,
) -> PyResult<Option<u16>> {
    use actix_web::http::header::{HeaderMap, HeaderName};
    use actix_web::http::{Method, Uri, Version};

    let target_len = path.len() + query_string.map_or(0, |query| query.len() + 1);
    if exceeds_server_head_limits("GET", target_len, headers) {
        return Ok(Some(431));
    }
    let target = match query_string {
        Some(query) => format!("{path}?{query}"),
        None => path.clone(),
    };
    // The server answers 400 to a target that it cannot parse.
    let Ok(uri) = Uri::try_from(client_encoded(&target).as_ref()) else {
        return Ok(Some(400));
    };
    let mut head = HeaderMap::new();
    for (name, value) in headers {
        let invalid = |error: &dyn std::fmt::Display| {
            pyo3::exceptions::PyValueError::new_err(format!("Invalid header {name:?}: {error}"))
        };
        let name = HeaderName::try_from(name.as_str()).map_err(|error| invalid(&error))?;
        let value = HeaderValue::from_str(value).map_err(|error| invalid(&error))?;
        head.append(name, value);
    }
    // A WebSocket handshake is an HTTP/1.1 request.
    if let Some(response) = crate::normalize::check_request_head(
        Version::HTTP_11,
        &Method::GET,
        &uri,
        &head,
        max_header_size,
    ) {
        return Ok(Some(response.status().as_u16()));
    }
    if uri.authority().is_some() {
        *path = uri.path().to_owned();
    }
    Ok(None)
}

/// Handle WebSocket test request - validates and routes WebSocket connections
///
/// Returns `(rejected, is_asgi_mount, handler_id, handler, path_params, scope, max_message_size)`.
/// `rejected` is the HTTP status of a handshake that the server refuses before
/// the upgrade: 400 or 431 for a head that fails the checks before routing,
/// 404 for a path with no WebSocket route. It is None otherwise.
/// When `is_asgi_mount` is true, `handler` is a raw ASGI application and the
/// caller must drive it with the scope, receive, and send triple.
/// `max_message_size` is `BOLT_WS_MAX_MESSAGE_SIZE`, the limit that the server applies.
#[pyfunction]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: the Python TestClient unpacks this tuple"
)]
pub fn handle_test_websocket(
    py: Python<'_>,
    app_id: u64,
    mut path: String,
    headers: Vec<(String, String)>,
    query_string: Option<String>,
) -> PyResult<(
    Option<u16>,
    bool,
    usize,
    Py<PyAny>,
    Py<PyAny>,
    Py<PyAny>,
    usize,
)> {
    use bolt_core::middleware::auth::authenticate;
    use bolt_core::permissions::{GuardResult, evaluate_guards};
    use bolt_core::router::parse_query_string;

    let entry = test_app(app_id)?;

    let app = entry.read();
    let max_message_size = app.config.ws_config.max_message_size;

    // The server checks the head before routing, as for each request.
    if let Some(status) = rejected_handshake_head(
        &mut path,
        &headers,
        query_string.as_deref(),
        app.config.max_header_size,
    )? {
        return Ok((
            Some(status),
            false,
            0,
            py.None(),
            py.None(),
            py.None(),
            max_message_size,
        ));
    }

    // Convert headers to map, with the `Cookie` lines joined as in production
    let mut header_map: AHashMap<String, String> = AHashMap::with_capacity(headers.len());
    for (name, value) in headers.iter() {
        insert_header_line(&mut header_map, &name.to_lowercase(), value);
    }

    // Origin validation for WebSocket
    let origin = header_map.get("origin");
    if let Some(origin_value) = origin {
        // The production check. A value that no header can hold is denied too.
        let origin_allowed = HeaderValue::from_str(origin_value).is_ok_and(|origin_header| {
            bolt_websocket::origin::validate_origin(
                Some(&origin_header),
                app.config.global_cors_config.as_ref(),
            )
        });

        if !origin_allowed {
            return Err(pyo3::exceptions::PyPermissionError::new_err(format!(
                "Origin not allowed: {}",
                origin_value
            )));
        }
    }

    // Normalize path
    let normalized_path = if path.len() > 1 && path.ends_with('/') {
        &path[..path.len() - 1]
    } else {
        &path
    };

    // Find WebSocket route. Each form of a `%XX` escape matches, as on the server.
    let route_path = normalize_request_path(normalized_path);
    let (route, path_params) = match app.websocket_router.find(&route_path) {
        Some((route, params)) => (route, params),
        // No route matched: fall back to a mounted ASGI app, as the server does.
        None => {
            return match find_websocket_mount_in_slice(&app.asgi_mounts, normalized_path) {
                Some(mount) => {
                    // The scheme follows BOLT_TRUSTED_PROXIES, as on the server.
                    let secure = bolt_core::middleware::client_ip::resolve_scheme_with(
                        || header_map.get("x-forwarded-proto").map(String::as_str),
                        Some(TEST_PEER_ADDR.ip()),
                        false,
                        &app.config.trusted_proxies,
                    ) == "https";
                    // Give the app the request path as sent, as the server does.
                    let scope = build_asgi_scope_from_parts(
                        py,
                        app.config.script_name.as_deref(),
                        &mount.prefix,
                        &path,
                        query_string.as_deref().unwrap_or_default().as_bytes(),
                        header_map
                            .iter()
                            .map(|(name, value)| (name.as_str(), value.as_bytes())),
                        secure,
                        Some(("127.0.0.1".to_string(), 0)),
                    )?;
                    Ok((
                        None,
                        true,
                        0,
                        mount.app.clone_ref(py),
                        pyo3::types::PyDict::new(py).into(),
                        scope,
                        max_message_size,
                    ))
                }
                None => Ok((
                    Some(404),
                    false,
                    0,
                    py.None(),
                    py.None(),
                    py.None(),
                    max_message_size,
                )),
            };
        }
    };

    let handler_id = route.handler_id;
    let handler = route.handler.clone_ref(py);
    // Rate limiting for WebSocket: address and header keys before auth,
    // identity keys after it.
    let mut client_ip = None;
    if let Some(route_meta) = app.route_metadata.get(handler_id)
        && let Some(ref rate_config) = route_meta.rate_limit_config
    {
        client_ip = (!matches!(rate_config.key, RateLimitKey::Header(_)))
            .then(|| {
                bolt_core::middleware::client_ip::resolve(
                    || {
                        header_map
                            .get("x-forwarded-for")
                            .into_iter()
                            .map(|value| Some(value.as_str()))
                    },
                    || {
                        header_map
                            .get("x-real-ip")
                            .map(|value| Some(value.as_str()))
                    },
                    Some(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST)),
                    &app.config.trusted_proxies,
                )
            })
            .flatten();
        if bolt_core::middleware::rate_limit::check_before_auth(
            &app.rate_limiters,
            handler_id,
            &header_map,
            client_ip.as_ref(),
            rate_config,
            "GET",
            &path,
        )
        .is_some()
        {
            return Err(pyo3::exceptions::PyPermissionError::new_err(
                "Rate limit exceeded",
            ));
        }
    }

    // Auth and guards for WebSocket
    // The auth context for the revocation check, which the Python test client
    // awaits before it starts the handler (the server awaits it in the handshake).
    let mut revocation_auth: Option<Py<PyDict>> = None;
    if let Some(route_meta) = app.route_metadata.get(handler_id) {
        let auth_ctx = if !route_meta.auth_backends.is_empty() {
            authenticate(&header_map, &route_meta.auth_backends)
        } else {
            None
        };
        if let (Some(_), Some(ctx)) = (
            route_meta.websocket_revocation_check.as_ref(),
            auth_ctx.as_ref(),
        ) {
            let context = PyDict::new(py).unbind();
            bolt_core::middleware::auth::populate_auth_context(&context, ctx, py);
            revocation_auth = Some(context);
        }

        if !route_meta.guards.is_empty() {
            match evaluate_guards(&route_meta.guards, auth_ctx.as_ref()) {
                GuardResult::Allow => {}
                GuardResult::Unauthorized => {
                    return Err(pyo3::exceptions::PyPermissionError::new_err(
                        "Authentication required",
                    ));
                }
                GuardResult::Forbidden(denial) => {
                    return Err(pyo3::exceptions::PyPermissionError::new_err(
                        denial.map_or_else(
                            || "Permission denied".to_string(),
                            |denial| denial.text.clone(),
                        ),
                    ));
                }
            }
        }

        // After guards, mirroring the production upgrade path: a rejected
        // upgrade must not spend the bucket it would have been counted in.
        if let Some(rate_config) = route_meta.rate_limit_config.as_ref()
            && bolt_core::middleware::rate_limit::check_after_auth(
                &app.rate_limiters,
                handler_id,
                &header_map,
                client_ip.as_ref(),
                auth_ctx.as_ref(),
                rate_config,
                "GET",
                &path,
            )
            .is_some()
        {
            return Err(pyo3::exceptions::PyPermissionError::new_err(
                "Rate limit exceeded",
            ));
        }
    }

    // Get type hints from route metadata for type coercion
    let ws_route_meta = app.route_metadata.get(handler_id);
    let empty_types: &TypeHints = &EMPTY_TYPES;
    let path_types = ws_route_meta.map_or(empty_types, |m| &m.path_types);
    let query_types = ws_route_meta.map_or(empty_types, |m| &m.query_types);
    let header_types = ws_route_meta.map_or(empty_types, |m| &m.header_types);
    let cookie_types = ws_route_meta.map_or(empty_types, |m| &m.cookie_types);

    // Build path_params dict with type coercion
    let max_param_length = app.config.max_param_length;
    let path_params_dict = pyo3::types::PyDict::new(py);
    // A value that is too long or a bad typed value rejects the upgrade, as in production.
    for (k, v) in path_params.iter() {
        set_param_item(
            py,
            &path_params_dict,
            k,
            v,
            path_types,
            max_param_length,
            "Path parameter",
        )?;
    }

    // Build scope dict
    let scope_dict = pyo3::types::PyDict::new(py);
    scope_dict.set_item("type", "websocket")?;
    // As the server: the script name (FORCE_SCRIPT_NAME), then the path.
    let script_name = app.config.script_name.as_deref();
    scope_dict.set_item("path", client_path(script_name, path))?;
    scope_dict.set_item("root_path", client_path(script_name, String::new()))?;
    if let Some(context) = revocation_auth {
        scope_dict.set_item("_bolt_revocation_auth", context)?;
    }

    // Parse the query string with the HTTP parser, as production does.
    let query_dict = pyo3::types::PyDict::new(py);
    // Each length check of a query value shares one pass over the raw query.
    let mut query_lens = QuerySentLens::new(
        query_string.as_deref().unwrap_or_default(),
        max_param_length,
    );
    if let Some(ref qs) = query_string {
        for (key, value) in &parse_query_string(qs) {
            set_query_item(py, &query_dict, key, value, query_types, &mut query_lens)?;
        }
    }
    // A sequence parameter takes each value of its repeated key, as in production.
    // Each value gets the length check, as the loop above checks only the last one.
    if let Some(ws_route_meta) = ws_route_meta {
        let sequences = query_sequences(&mut query_lens, &ws_route_meta.query_seq_fields)?;
        set_query_sequences(py, &query_dict, &sequences)?;
    }
    scope_dict.set_item("query_params", query_dict)?;

    let qs_bytes = query_string.as_ref().map(|s| s.as_bytes()).unwrap_or(b"");
    scope_dict.set_item("query_string", pyo3::types::PyBytes::new(py, qs_bytes))?;

    // A typed header with a bad value rejects the upgrade, as in production.
    let headers_dict = pyo3::types::PyDict::new(py);
    for (k, v) in header_map.iter() {
        set_declared_item(
            py,
            &headers_dict,
            k,
            v,
            header_types,
            max_param_length,
            "Header",
        )?;
    }
    scope_dict.set_item("headers", headers_dict)?;
    scope_dict.set_item("path_params", &path_params_dict)?;
    let subprotocols = bolt_websocket::requested_subprotocols(
        headers
            .iter()
            .filter(|(k, _)| k.eq_ignore_ascii_case("sec-websocket-protocol"))
            .map(|(_, v)| v.as_str()),
    );
    scope_dict.set_item("subprotocols", subprotocols)?;

    // Parse cookies
    let cookies_dict = pyo3::types::PyDict::new(py);
    if let Some(cookie_str) = header_map.get("cookie") {
        // A name can occur two times. The handler gets the last value, as in HTTP.
        for (key, value) in last_cookie_pairs(cookie_str) {
            set_declared_item(
                py,
                &cookies_dict,
                key,
                &value,
                cookie_types,
                max_param_length,
                "Cookie",
            )?;
        }
    }
    scope_dict.set_item("cookies", cookies_dict)?;

    let client_tuple = pyo3::types::PyTuple::new(py, ["127.0.0.1", "12345"])?;
    scope_dict.set_item("client", client_tuple)?;

    Ok((
        None,
        false,
        handler_id,
        handler,
        path_params_dict.into(),
        scope_dict.into(),
        max_message_size,
    ))
}

#[cfg(test)]
mod tests {
    use super::{
        RouteMetadataStore, Router, ServerConfig, TEST_ID_GEN, TestAppState, WebSocketRouter,
        destroy_test_app, register_test_middleware_metadata, registry,
    };
    use bolt_core::middleware::client_ip::TrustedProxies;
    use bolt_core::streaming::StreamConfig;
    use bolt_websocket::WsConfig;
    use parking_lot::RwLock;
    use pyo3::prelude::*;
    use pyo3::types::{PyCFunction, PyDict, PyModule};
    use std::sync::Arc;
    use std::sync::atomic::Ordering;
    use std::sync::mpsc;
    use std::time::Duration;

    /// Put an app with no routes and no Django settings into the registry.
    fn insert_app(py: Python<'_>) -> u64 {
        let id = TEST_ID_GEN.fetch_add(1, Ordering::Relaxed);
        let app = TestAppState {
            router: Arc::new(Router::new()),
            websocket_router: Arc::new(WebSocketRouter::new()),
            asgi_mounts: Arc::new(Vec::new()),
            mcp_mounts: Arc::new(Vec::new()),
            route_metadata: Arc::new(RouteMetadataStore::default()),
            dispatch: py.None(),
            config: ServerConfig {
                debug: false,
                max_header_size: None,
                max_payload_size: 1024 * 1024,
                max_param_length: 1024,
                asgi_mount_timeout: Duration::from_secs(30),
                native_route_timeout: Duration::from_secs(30),
                body_stream_timeout: Duration::from_secs(60),
                stream_config: StreamConfig {
                    sync_batch_size: 5,
                    channel_capacity: 32,
                    max_sync_threads: 1000,
                },
                ws_config: Arc::new(WsConfig {
                    max_connections: 10000,
                    channel_buffer_size: 100,
                    heartbeat_interval: Duration::from_secs(5),
                    client_timeout: Duration::from_secs(10),
                    max_message_size: 1024 * 1024,
                }),
                global_cors_config: None,
                trusted_proxies: Arc::new(TrustedProxies::parse(&[]).unwrap()),
                rate_limit_ipv6_prefix: 64,
                static_files_config: None,
                media_files_config: None,
                script_name: None,
            },
            global_compression_config: None,
            rate_limiters: Arc::default(),
            error_renderer: None,
            error_renderer_awaits: false,
        };
        registry().insert(id, Arc::new(RwLock::new(app)));
        id
    }

    /// The collector can free an unclosed TestClient in any Python call. Its
    /// finalizer then removes the app from the registry. A registration that
    /// calls Python must not hold the registry lock, or the removal waits forever.
    #[test]
    fn a_finalizer_during_registration_can_remove_a_test_app() {
        Python::initialize();
        let (sender, receiver) = mpsc::channel();
        std::thread::spawn(move || {
            let result = Python::attach(|py| -> PyResult<bool> {
                let app_id = insert_app(py);
                let module = PyModule::from_code(
                    py,
                    c"class Rps:\n    def __init__(self, release):\n        self.release = release\n\n    def __index__(self):\n        self.release()\n        return 10\n",
                    c"finalizer_during_registration.py",
                    c"finalizer_during_registration",
                )?;
                // `release` does what the finalizer of an unclosed TestClient does.
                let release = PyCFunction::new_closure(py, None, None, move |_args, _kwargs| {
                    destroy_test_app(app_id)
                })?;
                let rate_limit = PyDict::new(py);
                rate_limit.set_item("type", "rate_limit")?;
                rate_limit.set_item("rps", module.getattr("Rps")?.call1((release,))?)?;
                let meta = PyDict::new(py);
                meta.set_item("middleware", vec![rate_limit])?;
                // The keys that every route sends. Registration requires them.
                for flag in [
                    "needs_body",
                    "needs_query",
                    "needs_headers",
                    "needs_cookies",
                    "needs_path_params",
                    "is_static_route",
                    "needs_form_parsing",
                ] {
                    meta.set_item(flag, false)?;
                }
                meta.set_item("default_status_code", 200)?;
                register_test_middleware_metadata(py, app_id, vec![(0, meta.into_any().unbind())])?;
                Ok(registry().contains_key(&app_id))
            });
            sender.send(result.map_err(|e| e.to_string())).unwrap();
        });
        let still_registered = receiver
            .recv_timeout(Duration::from_secs(10))
            .expect("the registration waits for the registry lock that it holds")
            .unwrap();
        assert!(!still_registered, "the finalizer did not run");
    }
}

/// Native route handlers for bolt's own tests, written with `handler!` of
/// `bolt-native-abi`. `ECHO` echoes the request as JSON from another thread, as
/// a handler with its own runtime would. Its last path segment picks a case:
/// `hang` (never complete), `drop` (drop the responder), `status-<n>` and
/// `bad-header`.
mod native_test_handler {
    use bolt_native_abi::{self as abi, RequestRef, Responder, handler};
    use std::ffi::c_void;
    use std::fmt::Write;

    fn text(bytes: &[u8]) -> String {
        String::from_utf8_lossy(bytes).into_owned()
    }

    /// A JSON string. The test values need no more than this.
    fn json(value: &str) -> String {
        let mut out = String::with_capacity(value.len() + 2);
        out.push('"');
        for c in value.chars() {
            match c {
                '"' => out.push_str("\\\""),
                '\\' => out.push_str("\\\\"),
                c if (c as u32) < 0x20 => {
                    let _ = write!(out, "\\u{:04x}", c as u32);
                }
                c => out.push(c),
            }
        }
        out.push('"');
        out
    }

    fn echo(req: RequestRef<'_>) -> String {
        let params = match req.path_param(b"id") {
            Some(id) => format!("{{\"id\": {}}}", json(&text(id))),
            None => "{}".to_owned(),
        };
        let x_test = req
            .header(b"x-test")
            .map_or_else(|| "null".to_owned(), |v| json(&text(v)));
        format!(
            "{{\"method\": {}, \"path\": {}, \"query\": {}, \"params\": {}, \"x_test\": {}, \"client\": {}, \"body\": {}}}",
            json(&text(req.method())),
            json(&text(req.path())),
            json(&text(req.query())),
            params,
            x_test,
            json(&text(req.client_addr())),
            json(&text(req.body())),
        )
    }

    const JSON: (&[u8], &[u8]) = (b"content-type", b"application/json");

    handler!(pub static ECHO = c"bolt-test", |req: RequestRef<'_>, responder: Responder| {
        let case = text(req.path()).rsplit('/').next().unwrap_or("").to_owned();
        let body = echo(req);
        match case.as_str() {
            "hang" => std::mem::forget(responder),
            "drop" => drop(responder),
            "bad-header" => responder.send(200, &[(b"bad header", b"x"), JSON], body.as_bytes()),
            _ => {
                let status = case
                    .strip_prefix("status-")
                    .and_then(|n| n.parse().ok())
                    .unwrap_or(201);
                std::thread::spawn(move || {
                    let headers: [(&[u8], &[u8]); 4] = [
                        JSON,
                        (b"x-multi", b"a"),
                        (b"x-multi", b"b"),
                        (b"x-bolt-skip-cors", b"true"),
                    ];
                    responder.send(status, &headers, body.as_bytes());
                });
            }
        }
    });

    /// Completes with a null response, which the contract answers with 500.
    unsafe extern "C" fn null_response(
        _ctx: *mut c_void,
        _req: *const abi::Request,
        complete: abi::CompleteFn,
        token: *mut c_void,
    ) {
        // SAFETY: the token of this `call`, given back once.
        unsafe { complete(token, std::ptr::null()) };
    }

    /// Completes with a response whose `size` is smaller than v1.
    unsafe extern "C" fn small_response(
        _ctx: *mut c_void,
        _req: *const abi::Request,
        complete: abi::CompleteFn,
        token: *mut c_void,
    ) {
        let resp = abi::Response {
            size: 0,
            status: 200,
            headers: std::ptr::null(),
            n_headers: 0,
            body: abi::Slice::EMPTY,
        };
        // SAFETY: the token of this `call`, given back once.
        unsafe { complete(token, &resp) };
    }

    pub static NULL_RESPONSE: abi::HandlerV1 =
        abi::HandlerV1::new(c"bolt-test-null", std::ptr::null_mut(), null_response);
    pub static SMALL_RESPONSE: abi::HandlerV1 =
        abi::HandlerV1::new(c"bolt-test-small", std::ptr::null_mut(), small_response);
    pub static TOO_SMALL: abi::HandlerV1 = abi::HandlerV1 {
        size: 0,
        ..abi::HandlerV1::new(c"bolt-test-too-small", std::ptr::null_mut(), null_response)
    };
    pub static NO_CALL: abi::HandlerV1 = abi::HandlerV1 {
        call: None,
        ..abi::HandlerV1::new(c"bolt-test-no-call", std::ptr::null_mut(), null_response)
    };
}

/// A `django_bolt.native_handler.v1` capsule for bolt's own tests. `kind` is
/// `ok`, `null_response`, `small_response`, `no_call` or `too_small`.
#[pyfunction]
#[pyo3(signature = (kind="ok"))]
pub fn native_test_capsule(py: Python<'_>, kind: &str) -> PyResult<Py<PyAny>> {
    let handler: &'static bolt_native_abi::HandlerV1 = match kind {
        "ok" => &native_test_handler::ECHO,
        "null_response" => &native_test_handler::NULL_RESPONSE,
        "small_response" => &native_test_handler::SMALL_RESPONSE,
        "no_call" => &native_test_handler::NO_CALL,
        "too_small" => &native_test_handler::TOO_SMALL,
        _ => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "unknown kind {kind}"
            )));
        }
    };
    // SAFETY: the pointer is to a static, and the name is a static C string.
    unsafe {
        let capsule = pyo3::ffi::PyCapsule_New(
            std::ptr::from_ref(handler).cast_mut().cast(),
            bolt_native_abi::CAPSULE_NAME.as_ptr(),
            None,
        );
        Bound::from_owned_ptr_or_err(py, capsule).map(Bound::unbind)
    }
}
