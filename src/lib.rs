use pyo3::prelude::*;

use bolt_core::request::PyRequest;

mod dev_reload;
mod error_formatter;
mod handler;
mod logging;
mod native;
mod normalize;
#[cfg(unix)]
mod pg;
mod response_body;
mod response_helpers;
mod server;
mod testing;

/// Pure-Rust hot-path helpers re-exported for criterion benches
/// (benches/hot_path.rs links the rlib). Not part of the Python API.
pub mod bench_support {
    pub use bolt_core::router::{convert_path, parse_query_string};
    pub use bolt_core::type_coercion::{
        CoercedValue, DEFAULT_MAX_PARAM_LENGTH, TYPE_BOOL, TYPE_DATETIME, TYPE_DECIMAL, TYPE_INT,
        TYPE_STRING, TYPE_UUID, coerce_param,
    };
    pub use bolt_core::validation::parse_cookies_inline;
}

// Global allocator selection (mutually exclusive features)
// Use jemalloc for sustained loads with lower memory fragmentation
// Use mimalloc (default) for short-lived objects - often faster for web requests
#[cfg(all(feature = "jemalloc", feature = "mimalloc"))]
compile_error!("Features 'jemalloc' and 'mimalloc' are mutually exclusive. Enable only one.");

#[cfg(all(feature = "jemalloc", not(feature = "mimalloc")))]
#[global_allocator]
static GLOBAL: tikv_jemallocator::Jemalloc = tikv_jemallocator::Jemalloc;

#[cfg(all(feature = "mimalloc", not(feature = "jemalloc")))]
#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

// `gil_used = false` attests that this module is safe to run with the GIL
// disabled (free-threaded CPython, PEP 703). Without the attestation the
// interpreter re-enables the GIL at import and prints a RuntimeWarning.
// Shared state is Rust-owned: the router and metadata are read-only after
// registration, and the mutable parts use `OnceLock`, atomics, `DashMap`,
// or a `Mutex`. Every `#[pyclass]` is `frozen` or belongs to one request,
// stream, or connection.
#[pymodule(gil_used = false)]
fn _core(_py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(response_helpers::format_cookie_date, m)?)?;
    m.add_function(wrap_pyfunction!(
        response_helpers::resolve_response_file,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        response_helpers::populate_response_cookies,
        m
    )?)?;
    use crate::dev_reload::run_dev_reloader;
    use crate::server::{
        register_asgi_mounts, register_middleware_metadata, register_routes,
        register_websocket_routes, server_listening, start_server,
    };
    use crate::testing::{
        TestRateLimiters, close_test_worker_connections, create_test_app, destroy_test_app,
        handle_test_websocket, register_test_asgi_mounts, register_test_middleware_metadata,
        register_test_routes, register_test_websocket_routes, test_request,
    };

    // Class
    m.add_class::<PyRequest>()?;
    m.add_class::<bolt_loop::WorkerLoopScheduler>()?;
    m.add_function(wrap_pyfunction!(bolt_loop::worker_timer_count, m)?)?;
    m.add_function(wrap_pyfunction!(bolt_loop::worker_fd_watcher_count, m)?)?;
    m.add_function(wrap_pyfunction!(bolt_loop::thread_worker_loop, m)?)?;
    m.add_class::<bolt_core::lane::RequestLane>()?;
    #[cfg(unix)]
    m.add_class::<crate::pg::LibpqConnection>()?;
    m.add_class::<bolt_core::metadata::GuardCheck>()?;
    m.add_class::<bolt_core::middleware::auth::jwt::JwtSigner>()?;
    m.add_class::<bolt_core::middleware::auth::jwt::JwtAccessVerifier>()?;
    m.add_function(wrap_pyfunction!(
        bolt_core::middleware::auth::jwt::decode_jwt,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(bolt_core::lane::stop_idle_lanes, m)?)?;
    m.add_function(wrap_pyfunction!(
        bolt_core::type_coercion::parse_text_items,
        m
    )?)?;

    // Production server functions
    m.add_function(wrap_pyfunction!(register_routes, m)?)?;
    m.add_function(wrap_pyfunction!(crate::native::check_native_capsule, m)?)?;
    m.add_function(wrap_pyfunction!(register_websocket_routes, m)?)?;
    m.add_function(wrap_pyfunction!(register_asgi_mounts, m)?)?;
    m.add_function(wrap_pyfunction!(bolt_mcp::register_mcp_mounts, m)?)?;
    m.add_function(wrap_pyfunction!(register_middleware_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(start_server, m)?)?;
    m.add_function(wrap_pyfunction!(server_listening, m)?)?;
    m.add_function(wrap_pyfunction!(run_dev_reloader, m)?)?;

    // Test infrastructure functions (async-native, uses Actix test utilities)
    m.add_class::<TestRateLimiters>()?;
    m.add_function(wrap_pyfunction!(create_test_app, m)?)?;
    m.add_function(wrap_pyfunction!(destroy_test_app, m)?)?;
    m.add_function(wrap_pyfunction!(close_test_worker_connections, m)?)?;
    m.add_function(wrap_pyfunction!(register_test_routes, m)?)?;
    m.add_function(wrap_pyfunction!(register_test_websocket_routes, m)?)?;
    m.add_function(wrap_pyfunction!(register_test_asgi_mounts, m)?)?;
    m.add_function(wrap_pyfunction!(
        crate::testing::register_test_mcp_mounts,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(crate::testing::native_test_capsule, m)?)?;
    m.add_function(wrap_pyfunction!(register_test_middleware_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(test_request, m)?)?;
    m.add_function(wrap_pyfunction!(handle_test_websocket, m)?)?;

    Ok(())
}
