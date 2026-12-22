use actix_web::http::header::HeaderValue;
use ahash::AHashMap;
use once_cell::sync::OnceCell;
use pyo3::prelude::*;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::AtomicU64;
use std::time::Duration;

use crate::access_log::AccessLogger;
use crate::metadata::{CompressionConfig, CorsConfig, RouteMetadata, RouteMetadataStore};
use crate::middleware::client_ip::TrustedProxies;
use crate::middleware::rate_limit::RateLimiters;
use crate::router::Router;
use crate::streaming::StreamConfig;
pub use bolt_loop::TASK_LOCALS;

/// ASGI sub-application mount configuration.
///
/// `prefix` is normalized and static (e.g. "/", "/admin", "/django/accounts").
/// `app` is an ASGI callable: `(scope, receive, send) -> awaitable`.
pub struct AsgiMount {
    pub prefix: String,
    pub app: Py<PyAny>,
    /// False when the app serves HTTP only, such as Django's `ASGIHandler`.
    /// Read once at registration.
    pub websocket: bool,
}

impl AsgiMount {
    /// Check whether request path belongs to this mount.
    ///
    /// Matching rules:
    /// - "/" matches all paths
    /// - "/prefix" matches "/prefix" and "/prefix/..."
    #[inline]
    pub fn matches_path(&self, path: &str) -> bool {
        if self.prefix == "/" {
            return true;
        }

        if path == self.prefix {
            return true;
        }

        let prefix_len = self.prefix.len();
        path.len() > prefix_len
            && path.starts_with(&self.prefix)
            && path.as_bytes().get(prefix_len) == Some(&b'/')
    }
}

#[inline]
fn find_mount_in_slice<'a>(mounts: &'a [AsgiMount], path: &str) -> Option<&'a AsgiMount> {
    // Mounts are pre-sorted by descending prefix length.
    mounts.iter().find(|mount| mount.matches_path(path))
}

/// Find the mounted ASGI app for a WebSocket path. Skip HTTP-only mounts.
#[inline]
pub fn find_websocket_mount_in_slice<'a>(
    mounts: &'a [AsgiMount],
    path: &str,
) -> Option<&'a AsgiMount> {
    // Mounts are pre-sorted by descending prefix length.
    mounts
        .iter()
        .find(|mount| mount.websocket && mount.matches_path(path))
}

/// Which security policy a file-serving scope uses.
///
/// Branch points: dangerous-content-type rewrite (media only) and
/// Django staticfiles finders fallback (static only, in debug).
#[derive(Clone, Copy, Debug)]
pub enum ServeMode {
    Static,
    Media,
}

/// Runtime configuration for a static or media files scope.
///
/// Built once at startup and shared across workers via `Arc<ScopeConfig>`.
/// Everything here is pre-validated / pre-canonicalized so the request hot
/// path is allocation-free:
/// - `directories`: canonical, absolute paths — no per-request `canonicalize()`
///   on the directory.
/// - `csp_header` / `cache_control`: pre-parsed `HeaderValue`, cloned (cheap,
///   Bytes-backed) per response — no per-request `from_str` validation.
#[derive(Clone, Debug)]
pub struct ScopeConfig {
    pub url_prefix: String,
    pub directories: Vec<ServeDir>,
    pub csp_header: Option<HeaderValue>,
    pub cache_control: Option<HeaderValue>,
    pub mode: ServeMode,
    /// The roots of the Django staticfiles finders. `Some` turns on the
    /// finders fallback inside `handle_file`, only for `ServeMode::Static`
    /// with `DEBUG=True`. A file from a finder must stay inside its root.
    pub django_finders: Option<Vec<FinderRoot>>,
}

/// One directory that a static or media scope serves, read once at startup.
#[derive(Clone, Debug)]
pub struct ServeDir {
    /// The URL prefix of a `(prefix, path)` entry of `STATICFILES_DIRS`,
    /// with a trailing `/`, as Django's `FileSystemFinder` uses it. A request
    /// path must start with it. `None` serves the directory at the scope root.
    pub prefix: Option<String>,
    /// The canonical, absolute directory.
    pub root: PathBuf,
}

impl ServeDir {
    /// A directory with no URL prefix.
    pub fn at_root(root: PathBuf) -> Self {
        Self { prefix: None, root }
    }
}

/// The directory of one staticfiles finder location, read once at startup.
#[derive(Clone, Debug)]
pub struct FinderRoot {
    /// The absolute path that the finder gives, before symlinks resolve.
    /// A path that a finder finds in this root starts with it.
    pub location: PathBuf,
    /// The canonical form of `location`, resolved at startup. The canonical
    /// path of a found file must start with it. `None` when the directory
    /// did not exist at startup: a request then resolves it.
    pub canonical: Option<PathBuf>,
}

pub struct AppState {
    pub dispatch: Py<PyAny>,
    pub debug: bool,
    pub max_payload_size: usize,
    /// `BOLT_BODY_SPOOL_THRESHOLD`. A body longer than this many bytes goes to
    /// a temporary file as it arrives, not to memory. None: every body is read
    /// into memory.
    pub body_spool_threshold: Option<usize>,
    /// Max byte length for path/query/form/header/cookie parameter values.
    /// Resolved once at startup from DJANGO_BOLT_MAX_PARAM_LENGTH (see
    /// `type_coercion::resolve_max_param_length`); read directly on the hot path.
    pub max_param_length: usize,
    pub asgi_mount_timeout: Duration,
    /// How long a native route handler has to call `complete`.
    pub native_route_timeout: Duration,
    /// Streaming limits, read once at startup (see `StreamConfig::read`).
    pub stream_config: StreamConfig,
    pub global_cors_config: Option<CorsConfig>, // Global CORS configuration from Django settings
    pub global_compression_config: Option<Arc<CompressionConfig>>, // Global compression configuration used by middleware
    /// Deployment-wide forwarding-header trust policy.
    pub trusted_proxies: Arc<TrustedProxies>,
    /// The rate-limit buckets. All workers of a process share one.
    pub rate_limiters: Arc<RateLimiters>,
    /// The routes, their metadata and the ASGI mounts of this app. The server
    /// and each test app own their own, so one request pipeline serves both.
    pub router: Arc<Router>,
    pub route_metadata: Arc<RouteMetadataStore>,
    pub asgi_mounts: Arc<Vec<AsgiMount>>,
    pub extensions: http::Extensions, // Per-app state owned by higher-level crates (e.g. bolt-mcp mounts).
    pub static_files_config: Option<Arc<ScopeConfig>>,
    pub media_files_config: Option<Arc<ScopeConfig>>,
    /// The loggers of the access log, read at startup. Index 0 is `django.server`.
    /// The filter of a route holds the index of its logger. Empty when the log is off.
    pub access_loggers: Vec<AccessLogger>,
    /// `error_handlers.render_core_error` bound to the error formatter of the
    /// app. None when the app has no formatter. Called on error responses only.
    pub error_renderer: Option<Py<PyAny>>,
    /// True when `error_renderer` is a coroutine function: the formatter is
    /// async and can suspend. Startup reads this one time.
    pub error_renderer_awaits: bool,
    /// `FORCE_SCRIPT_NAME`, read at startup. None when it is not set or empty.
    /// The proxy removes it from the path, so the router never sees it.
    pub script_name: Option<Arc<str>>,
}

pub static GLOBAL_ROUTER: OnceCell<Arc<Router>> = OnceCell::new();
pub static GLOBAL_ASGI_MOUNTS: OnceCell<Arc<Vec<AsgiMount>>> = OnceCell::new();
pub static ROUTE_METADATA_TEMP: OnceCell<AHashMap<usize, RouteMetadata>> = OnceCell::new(); // Temporary storage before CORS injection

/// Find the mounted ASGI app for a path.
#[inline]
pub fn find_asgi_mount<'a>(state: &'a AppState, path: &str) -> Option<&'a AsgiMount> {
    find_mount_in_slice(state.asgi_mounts.as_ref(), path)
}

/// Find the mounted ASGI app for a WebSocket path, as `find_asgi_mount` does.
#[inline]
pub fn find_websocket_mount<'a>(state: &'a AppState, path: &str) -> Option<&'a AsgiMount> {
    find_websocket_mount_in_slice(state.asgi_mounts.as_ref(), path)
}

// Sync streaming thread limiting to prevent thread exhaustion DoS
// Tracks number of active sync streaming threads (each uses an OS thread)
pub static ACTIVE_SYNC_STREAMING_THREADS: AtomicU64 = AtomicU64::new(0);

// ── Per-thread Python thread-state pinning ──────────────────────────────────
//
// PyGILState_Ensure creates a fresh PyThreadState for a thread that has none
// and PyGILState_Release destroys it again when the matching Ensure created
// it. Every fresh thread state mmaps a 16KiB frame-datastack chunk on first
// use and munmaps it on teardown — one mmap+munmap pair per `Python::attach`
// (i.e. per request on tokio worker threads; measured ~17% of native samples
// on the sync dispatch path).
//
// `pin_python_thread_state` runs in tokio's on_thread_start: it creates the
// thread state once and releases the GIL while KEEPING the state cached, so
// every later attach is a counter bump on the existing state. The matching
// on_thread_stop hook restores and properly releases it so recycled
// blocking-pool threads don't leak thread states.

thread_local! {
    static PINNED_TSTATE: std::cell::Cell<*mut pyo3::ffi::PyThreadState> =
        const { std::cell::Cell::new(std::ptr::null_mut()) };
}

pub fn pin_python_thread_state() {
    unsafe {
        if pyo3::ffi::Py_IsInitialized() == 0 {
            return;
        }
        // Creates (and caches) a thread state for this thread; GIL held after.
        let _gstate = pyo3::ffi::PyGILState_Ensure();
        // Release the GIL but keep the thread state alive and registered.
        let tstate = pyo3::ffi::PyEval_SaveThread();
        PINNED_TSTATE.with(|c| c.set(tstate));
    }
}

pub fn unpin_python_thread_state() {
    unsafe {
        if pyo3::ffi::Py_IsInitialized() == 0 {
            return;
        }
        let tstate = PINNED_TSTATE.with(|c| c.replace(std::ptr::null_mut()));
        if tstate.is_null() {
            return;
        }
        // Re-acquire the GIL on our pinned state, then release it through the
        // gilstate API — the counter drops to zero and the state is destroyed.
        pyo3::ffi::PyEval_RestoreThread(tstate);
        pyo3::ffi::PyGILState_Release(pyo3::ffi::PyGILState_STATE::PyGILState_UNLOCKED);
    }
}
