use actix_http::KeepAlive;
use actix_web::{
    self as aw, App, HttpRequest, HttpResponse, HttpServer, http::header::HeaderValue, web,
};
use ahash::AHashMap;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use socket2::{Domain, Protocol, Socket, Type};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use crate::handler::handle_request;
use bolt_asgi::asgi_mounts::validate_and_sort_asgi_mounts;
use bolt_core::bind_addr::resolve_bind_addr;
use bolt_core::metadata::{CompressionConfig, CorsConfig, RouteMetadata, RouteMetadataStore};
use bolt_core::middleware::client_ip::TrustedProxies;
use bolt_core::middleware::compression::CompressionMiddleware;
use bolt_core::middleware::cors::CorsMiddleware;
use bolt_core::middleware::rate_limit::{DEFAULT_IPV6_PREFIX, RateLimiters};
use bolt_core::router::normalize_request_path;
use bolt_core::settings::{
    DjangoSettings, env_flag, env_non_negative_int, env_positive_int, env_var,
    improperly_configured,
};
use bolt_core::state::{
    AppState, GLOBAL_ASGI_MOUNTS, GLOBAL_ROUTER, ROUTE_METADATA_TEMP, ScopeConfig, ServeDir,
    ServeMode, TASK_LOCALS, find_websocket_mount,
};
use bolt_core::static_files::{handle_file, load_finder_roots};
use bolt_core::streaming::StreamConfig;
use bolt_websocket::{
    GLOBAL_WEBSOCKET_ROUTER, WebSocketRouter, WsConfig, WsTarget, handle_websocket_upgrade,
    is_websocket_upgrade,
};

/// Reject URL prefixes containing actix scope path-param syntax.
///
/// `web::scope("/media/{tenant}")` silently compiles into a parameterized
/// scope: the `{tenant}` segment becomes a wildcard, not the literal four
/// characters the operator wrote. We refuse to mount in that case so the
/// misconfig surfaces at startup rather than as a confusing routing bug.
fn is_literal_prefix(prefix: &str) -> bool {
    !prefix.contains(['{', '}'])
}

/// Coerce a Django settings value to a path string. STATIC_ROOT / MEDIA_ROOT /
/// STATICFILES_DIRS entries are commonly `Path` objects (`BASE_DIR / "static"`),
/// so fall back to `str()` rather than failing the `String` extraction.
fn settings_path_to_string(obj: &Bound<'_, PyAny>) -> Option<String> {
    obj.extract::<String>()
        .or_else(|_| {
            obj.call_method0("__str__")
                .and_then(|s| s.extract::<String>())
        })
        .ok()
}

/// A configured directory before startup resolves it: the URL prefix with a
/// trailing `/` (only a `(prefix, path)` entry has one) and the path.
type ConfiguredDir = (Option<String>, String);

/// Read one entry of `STATICFILES_DIRS`, as Django's `FileSystemFinder` does.
///
/// An entry is a path, or a `(prefix, path)` pair (a tuple or a list). Gives
/// the URL prefix with a trailing `/`, and the path. An empty prefix is no
/// prefix, as in Django. Gives `None` for an empty path and for an entry of
/// another shape; such an entry gets a warning.
fn staticfiles_dir_entry(entry: &Bound<'_, PyAny>) -> Option<ConfiguredDir> {
    let pair = entry.is_instance_of::<PyTuple>() || entry.is_instance_of::<PyList>();
    let (prefix, path) = if pair {
        match entry.extract::<(String, Bound<'_, PyAny>)>() {
            Ok((prefix, path)) => (prefix, path),
            Err(_) => {
                warn_invalid_staticfiles_dir(entry);
                return None;
            }
        }
    } else {
        (String::new(), entry.clone())
    };
    let Some(dir) = settings_path_to_string(&path) else {
        warn_invalid_staticfiles_dir(entry);
        return None;
    };
    if dir.is_empty() || dir == "None" {
        return None;
    }
    let prefix = (!prefix.is_empty()).then(|| format!("{prefix}/"));
    Some((prefix, dir))
}

fn warn_invalid_staticfiles_dir(entry: &Bound<'_, PyAny>) {
    let shown = entry
        .repr()
        .map(|repr| repr.to_string())
        .unwrap_or_else(|_| "<entry>".to_string());
    eprintln!(
        "[django-bolt] Warning: Static files: STATICFILES_DIRS entry {shown} is not a path \
         or a (prefix, path) pair. Bolt does not use it."
    );
}

/// Canonicalize the configured serve directories once, at startup.
///
/// The request hot path joins the user-supplied relative path onto these
/// roots and canonicalizes the *result* to enforce the no-escape boundary.
/// Canonicalizing the root here (rather than per request) removes a
/// multi-syscall `realpath(3)` from every single static/media request.
///
/// Each directory keeps its URL prefix, if it has one. Bolt does not use a
/// directory that does not exist or that it cannot resolve. It prints a
/// warning with the path of that directory, not with its prefix.
fn canonicalize_serve_dirs(dirs: &[ConfiguredDir], url_prefix: &str, label: &str) -> Vec<ServeDir> {
    dirs.iter()
        .filter_map(|(prefix, dir)| match Path::new(dir).canonicalize() {
            Ok(root) if root.is_dir() => Some(ServeDir {
                prefix: prefix.clone(),
                root,
            }),
            Ok(_) => {
                eprintln!(
                    "[django-bolt] Warning: {}: not a directory for {}: {}",
                    label, url_prefix, dir
                );
                None
            }
            Err(e) => {
                eprintln!(
                    "[django-bolt] Warning: {}: cannot resolve directory for {}: {} ({})",
                    label, url_prefix, dir, e
                );
                None
            }
        })
        .collect()
}

/// Cache visibility for the `Cache-Control` directive. Picked per-source:
/// static assets are admin-curated and identical for every user, so `public`
/// is correct for CDN/proxy caching. Media is per-user content where the URL
/// is often the only access gate — `public` would let shared caches hand one
/// user's uploads to another.
#[derive(Clone, Copy, Debug)]
enum CacheVisibility {
    Public,
    Private,
}

impl CacheVisibility {
    fn directive(self) -> &'static str {
        match self {
            CacheVisibility::Public => "public",
            CacheVisibility::Private => "private",
        }
    }
}

/// Read a `BOLT_*_MAX_AGE` Django setting and return a pre-built `Cache-Control`
/// `HeaderValue` (e.g. `"public, max-age=31536000"` or `"private, max-age=300"`).
///
/// Validation (all at startup so the request path stays a plain header clone):
/// - Missing / None → no header
/// - A value that is not an int of 0 or more → `ImproperlyConfigured`
fn read_max_age_setting(
    settings: &DjangoSettings<'_>,
    name: &str,
    visibility: CacheVisibility,
) -> PyResult<Option<HeaderValue>> {
    if settings.get(name)?.is_none_or(|value| value.is_none()) {
        return Ok(None);
    }
    let max_age: u64 = settings.non_negative_int(name, 0)?;
    let value = format!("{}, max-age={}", visibility.directive(), max_age);
    Ok(Some(
        HeaderValue::from_str(&value).expect("a directive and an int are ASCII"),
    ))
}

/// Read `BOLT_RATE_LIMIT_IPV6_PREFIX`: the prefix length of the network that a
/// rate limit keys an IPv6 client on. `runbolt` and the test clients read it here,
/// in `ServerConfig::read`.
fn read_rate_limit_ipv6_prefix(settings: &DjangoSettings<'_>) -> PyResult<u8> {
    settings.int_up_to("BOLT_RATE_LIMIT_IPV6_PREFIX", 128, DEFAULT_IPV6_PREFIX)
}

/// Remove the script name from the front of a `STATIC_URL` or `MEDIA_URL`.
///
/// Django puts `FORCE_SCRIPT_NAME` in front of a relative `STATIC_URL`, and a
/// project under a sub-path often writes it in front itself. The proxy removes
/// the script name from the path, so Bolt serves the files without it, as
/// WhiteNoise does.
///
/// Django puts the whole script prefix in front, so `FORCE_SCRIPT_NAME`
/// `"/myapp//"` gives `"/myapp//static/"`. Bolt keeps one slash of the rest,
/// as for `"/myapp/"`. Python refuses a URL that is the script name at startup,
/// before this runs (see `_script_prefix.refuse_files_at_script_name`).
pub(crate) fn without_script_name<'a>(url: &'a str, script_name: Option<&str>) -> &'a str {
    let script_name = script_name.map_or("", |name| name.trim_end_matches('/'));
    match url.strip_prefix(script_name) {
        Some(rest) if !script_name.is_empty() && rest.starts_with('/') => {
            &rest[rest.len() - rest.trim_start_matches('/').len() - 1..]
        }
        _ => url,
    }
}

/// The scope prefix for a static URL such as `"/static/"`, or None when the
/// URL cannot be mounted. An empty prefix (`"/"`) would shadow every route.
pub(crate) fn static_scope_prefix(static_url: &str) -> Option<String> {
    // Normalize URL prefix (remove trailing slash for actix-files)
    let url_prefix = static_url.trim_end_matches('/');
    if url_prefix.is_empty() {
        return None;
    }
    if !is_literal_prefix(url_prefix) {
        eprintln!(
            "[django-bolt] Warning: STATIC_URL contains scope-param chars \
             (got {:?}); refusing to mount. Use a literal prefix like \"/static/\".",
            static_url
        );
        return None;
    }
    Some(url_prefix.to_string())
}

/// The Django settings that `runbolt` and the test client both read.
///
/// One reader keeps the test client on the production configuration: the
/// same limits, CORS, static and media scopes, and proxy trust.
#[derive(Clone)]
pub(crate) struct ServerConfig {
    pub debug: bool,
    /// `BOLT_MAX_HEADER_SIZE`. None when it is not set: then the limits of
    /// actix-http apply, and Bolt checks no header size.
    pub max_header_size: Option<usize>,
    pub max_payload_size: usize,
    pub max_param_length: usize,
    pub asgi_mount_timeout: Duration,
    pub native_route_timeout: Duration,
    pub stream_config: StreamConfig,
    pub ws_config: Arc<WsConfig>,
    pub global_cors_config: Option<CorsConfig>,
    pub trusted_proxies: Arc<TrustedProxies>,
    /// `BOLT_RATE_LIMIT_IPV6_PREFIX`: the network that an IPv6 client keys on.
    pub rate_limit_ipv6_prefix: u8,
    pub static_files_config: Option<Arc<ScopeConfig>>,
    pub media_files_config: Option<Arc<ScopeConfig>>,
    /// `FORCE_SCRIPT_NAME`. None when it is not set or empty.
    pub script_name: Option<Arc<str>>,
}

impl ServerConfig {
    pub(crate) fn from_django_settings(py: Python<'_>) -> PyResult<Self> {
        Self::read(py, true)
    }

    /// Read the settings. Without `read_cors_and_files`, skip the CORS, static
    /// and media settings, for a test client with `read_django_settings=False`.
    pub(crate) fn read(py: Python<'_>, read_cors_and_files: bool) -> PyResult<Self> {
        // Parse deployment proxy trust once. Python validation preserves Django's
        // ImproperlyConfigured error for malformed settings.
        let trusted_proxies = Arc::new(TrustedProxies::from_django_settings(py)?);

        // A missing setting gives the default. A present setting with the wrong
        // type raises ImproperlyConfigured that names the setting.
        let settings = DjangoSettings::load(py)?;
        let debug = settings.truth_flag("DEBUG", false)?;
        let max_header_size = settings.optional_non_negative_int("BOLT_MAX_HEADER_SIZE")?;
        let max_payload_size = settings.non_negative_int("BOLT_MAX_UPLOAD_SIZE", 1024 * 1024)?; // Default 1MB
        let asgi_mount_timeout =
            settings.positive_seconds("BOLT_ASGI_MOUNT_TIMEOUT", Duration::from_secs(30))?; // Default 30s
        let native_route_timeout =
            settings.positive_seconds("BOLT_NATIVE_ROUTE_TIMEOUT", Duration::from_secs(30))?;
        let stream_config = StreamConfig::read(&settings)?;
        let rate_limit_ipv6_prefix = read_rate_limit_ipv6_prefix(&settings)?;
        let ws_config = Arc::new(WsConfig::from_django_settings(&settings)?);
        let script_name: Option<Arc<str>> = settings
            .optional_str("FORCE_SCRIPT_NAME")?
            .filter(|name| !name.is_empty())
            .map(Arc::from);

        let (global_cors_config, static_files_config, media_files_config) = if read_cors_and_files {
            read_cors_and_file_scopes(&settings, debug, script_name.as_deref())?
        } else {
            (None, None, None)
        };

        // Resolve DJANGO_BOLT_MAX_PARAM_LENGTH and the digit limit of int() once
        // at startup, not per request.
        let max_param_length = bolt_core::type_coercion::resolve_max_param_length(py)?;
        bolt_core::type_coercion::resolve_int_max_str_digits(py)?;
        // Lanes and the Python thread pools start later. Check their variables
        // now, so an invalid value stops startup.
        bolt_core::lane::configure_idle_time(py)?;
        py.import("django_bolt.concurrency")?
            .call_method0("check_pool_environment")?;

        Ok(Self {
            debug,
            max_header_size,
            max_payload_size,
            max_param_length,
            asgi_mount_timeout,
            native_route_timeout,
            stream_config,
            ws_config,
            global_cors_config,
            trusted_proxies,
            rate_limit_ipv6_prefix,
            static_files_config,
            media_files_config,
            script_name,
        })
    }

    /// Replace the global CORS config with an explicit origin list. A `"*"`
    /// entry allows every origin, as `CORS_ALLOW_ALL_ORIGINS` does. An empty
    /// list gives no global CORS config, as an empty setting does.
    pub(crate) fn set_cors_origins(&mut self, origins: Vec<String>) {
        let allow_all = origins.iter().any(|origin| origin == "*");
        self.global_cors_config = if origins.is_empty() {
            None
        } else {
            let origins = if allow_all {
                vec!["*".to_string()]
            } else {
                origins
            };
            Some(CorsConfig {
                origin_set: origins.iter().cloned().collect(),
                origins,
                allow_all_origins: allow_all,
                ..Default::default()
            })
        };
    }
}

/// The global CORS config, the static scope and the media scope.
type CorsAndFileScopes = (
    Option<CorsConfig>,
    Option<Arc<ScopeConfig>>,
    Option<Arc<ScopeConfig>>,
);

/// Read the CORS, static and media settings. A setting with the wrong type
/// raises `ImproperlyConfigured` that names the setting.
fn read_cors_and_file_scopes(
    settings: &DjangoSettings<'_>,
    debug: bool,
    script_name: Option<&str>,
) -> PyResult<CorsAndFileScopes> {
    let py = settings.py();

    // Read django-cors-headers compatible CORS settings
    let origins = settings
        .str_list("CORS_ALLOWED_ORIGINS")?
        .unwrap_or_default();
    let origin_regex_patterns = settings
        .str_list("CORS_ALLOWED_ORIGIN_REGEXES")?
        .unwrap_or_default();
    let allow_all = settings.bool("CORS_ALLOW_ALL_ORIGINS", false)?;
    let credentials = settings.bool("CORS_ALLOW_CREDENTIALS", false)?;
    let methods = settings.str_list("CORS_ALLOW_METHODS")?;
    let headers = settings.str_list("CORS_ALLOW_HEADERS")?;
    let expose_headers = settings.str_list("CORS_EXPOSE_HEADERS")?;
    let max_age = settings.optional_u32("CORS_PREFLIGHT_MAX_AGE")?;

    // Read static files configuration from Django settings
    // STATIC_URL: URL prefix for static files (e.g., "/static/")
    // STATIC_ROOT: Directory where collectstatic gathers files
    // STATICFILES_DIRS: Additional directories to search for static files
    let static_data = (|| -> PyResult<Option<(String, Vec<ConfiguredDir>)>> {
        // Get STATIC_URL (required for static serving)
        let Some(static_url) = settings.optional_str("STATIC_URL")? else {
            return Ok(None); // No static URL configured
        };

        let Some(url_prefix) = static_scope_prefix(without_script_name(&static_url, script_name))
        else {
            return Ok(None);
        };

        // Each directory with its URL prefix: only a `(prefix, path)` entry
        // of STATICFILES_DIRS has one.
        let mut directories: Vec<ConfiguredDir> = Vec::new();

        // Get STATIC_ROOT (primary location for collected static files).
        // Defaults to None in Django when not configured -- skip None so we
        // don't push the literal string "None".
        if let Some(static_root) = settings.get("STATIC_ROOT")?
            && !static_root.is_none()
            && let Some(root_str) = settings_path_to_string(&static_root)
            && !root_str.is_empty()
        {
            directories.push((None, root_str));
        }

        // Get STATICFILES_DIRS (additional directories). Convert element-wise
        // rather than `extract::<Vec<String>>`, which would fail the whole
        // list on the first Path entry. A `(prefix, path)` entry serves its
        // files under `prefix/`, as Django's FileSystemFinder does.
        if let Some(static_dirs) = settings.get("STATICFILES_DIRS")?
            && let Ok(iter) = static_dirs.try_iter()
        {
            for entry in iter.flatten() {
                if let Some(dir) = staticfiles_dir_entry(&entry)
                    && !directories.contains(&dir)
                {
                    directories.push(dir);
                }
            }
        }

        // Note: empty `directories` is NOT bailed on here. In DEBUG the
        // scope still registers so its staticfiles-finders fallback can
        // serve admin/app static (mirrors Django runserver). The
        // register-or-not decision is made where DEBUG is known.
        Ok(Some((url_prefix, directories)))
    })()?;

    // Read media files configuration from Django settings
    // MEDIA_URL: URL prefix for media files (e.g., "/media/")
    // MEDIA_ROOT: Local directory for user uploaded files
    let media_data = (|| -> PyResult<Option<(String, String)>> {
        // Get MEDIA_URL (required for media serving)
        let Some(media_url) = settings.optional_str("MEDIA_URL")? else {
            return Ok(None); // No media URL configured
        };
        let media_url = without_script_name(&media_url, script_name);

        // MEDIA_URL must be a path-style prefix (e.g. "/media/") — CDN-style
        // full URLs and missing leading slash produce malformed scope prefixes.
        if !media_url.starts_with('/') {
            eprintln!(
                "[django-bolt] Warning: MEDIA_URL must start with '/' for in-process serving (got {:?}); ignoring.",
                media_url
            );
            return Ok(None);
        }
        let url_prefix = media_url.trim_end_matches('/').to_string();
        if url_prefix.is_empty() {
            return Ok(None); // MEDIA_URL = "/"; would shadow every route
        }
        if !is_literal_prefix(&url_prefix) {
            eprintln!(
                "[django-bolt] Warning: MEDIA_URL contains scope-param chars \
                     (got {:?}); refusing to mount. Use a literal prefix like \"/media/\".",
                media_url
            );
            return Ok(None);
        }

        // Get MEDIA_ROOT (local directory for uploaded files)
        // MEDIA_ROOT can be a Path object, so convert via str()
        // Skip if unset/None to avoid converting it to the string "None".
        let media_root = match settings.get("MEDIA_ROOT")? {
            Some(r) if !r.is_none() => r,
            _ => return Ok(None),
        };

        let root_str = match settings_path_to_string(&media_root) {
            Some(s) if !s.is_empty() => s,
            _ => return Ok(None),
        };

        // MEDIA_ROOT must be an absolute path. A relative root (including
        // Path('') which str()s to ".") would canonicalize to the server's
        // CWD on every request — exposing source files at /media/*.
        if !Path::new(&root_str).is_absolute() {
            eprintln!(
                "[django-bolt] Warning: MEDIA_ROOT must be an absolute path (got {:?}); ignoring.",
                root_str
            );
            return Ok(None);
        }

        Ok(Some((url_prefix, root_str)))
    })()?;

    // Read CSP configuration from Django settings (Django 6.0+ SECURE_CSP).
    // Python builds the policy with the rules of Django, without a nonce.
    // The header is built and *parsed into a HeaderValue once* at startup,
    // so the request hot path becomes a `clone()` (Bytes-backed, ~1ns)
    // rather than a fresh `HeaderValue::from_str` validation pass per
    // response. Same pattern as `BOLT_*_MAX_AGE` cache-control headers.
    // See: https://docs.djangoproject.com/en/6.0/ref/csp/
    let csp_policy: Option<String> = py
        .import("django_bolt.middleware.compiler")?
        .getattr("get_static_files_csp")?
        .call0()?
        .extract()?;
    let csp_header = match csp_policy {
        None => None,
        Some(policy) => Some(HeaderValue::from_str(&policy).map_err(|_| {
            improperly_configured(
                py,
                format!("SECURE_CSP gives a value that is not valid in an HTTP header: {policy:?}"),
            )
        })?),
    };

    // Read & validate cache-control max-age settings (integer seconds).
    // Built once here so the per-request hot path is a plain header insert.
    // Rules:
    //   - missing / None: no Cache-Control header sent (current behavior)
    //   - not an int of 0 or more: ImproperlyConfigured
    //   - >= 0:            "public, max-age=N"
    // Static is admin-curated and identical for every user — `public` lets
    // CDNs cache aggressively. Media is per-user content where the URL is
    // often the only access gate; `private` keeps shared caches from
    // serving one user's uploads to another.
    let static_cache_control =
        read_max_age_setting(settings, "BOLT_STATIC_MAX_AGE", CacheVisibility::Public)?;
    let media_cache_control =
        read_max_age_setting(settings, "BOLT_MEDIA_MAX_AGE", CacheVisibility::Private)?;

    // Validate CORS configuration: wildcard + credentials is invalid per spec
    if allow_all && credentials {
        eprintln!(
            "[django-bolt] Warning: CORS_ALLOW_ALL_ORIGINS=True with CORS_ALLOW_CREDENTIALS=True is invalid."
        );
        eprintln!(
            "[django-bolt] Per CORS spec, wildcard origin (*) cannot be used with credentials."
        );
        eprintln!("[django-bolt] CORS will reflect the request origin instead of using wildcard.");
    }

    // Build global CORS config if any CORS settings are configured
    let global_cors_config =
        if !origins.is_empty() || !origin_regex_patterns.is_empty() || allow_all {
            let mut cors_origins = origins.clone();

            // If CORS_ALLOW_ALL_ORIGINS = True, use wildcard
            if allow_all {
                cors_origins = vec!["*".to_string()];
            }

            // A pattern or a name that Rust cannot use stops startup. The
            // error names the setting and the value.
            Some(
                CorsConfig::from_django_settings(
                    cors_origins,
                    origin_regex_patterns.clone(),
                    allow_all,
                    credentials,
                    methods,
                    headers,
                    expose_headers,
                    max_age,
                )
                .map_err(|message| improperly_configured(py, format!("{message}.")))?,
            )
        } else {
            None
        };

    // Build static files configuration.
    // Directories are canonicalized ONCE here so the request hot path never
    // runs `canonicalize()` (a multi-syscall realpath) on the directory root.
    // In DEBUG the finders fallback serves app static. Their roots are read
    // and canonicalized here too, so a request checks a found file with no
    // `canonicalize()` of a root.
    let django_finders = if debug && static_data.is_some() {
        Some(load_finder_roots(py)?)
    } else {
        None
    };
    let static_files_config = static_data.and_then(|(url_prefix, directories)| {
        let valid_dirs = canonicalize_serve_dirs(&directories, &url_prefix, "Static files");
        // Register the scope when we have real directories to serve OR we're in
        // DEBUG. In DEBUG the staticfiles-finders fallback resolves admin/app
        // static (the dev equivalent of Django runserver), so an empty
        // STATIC_ROOT is fine. In production with no valid dirs we do NOT
        // register: finders are disabled there by design, so the scope would
        // only 404 — run collectstatic to populate STATIC_ROOT.
        if valid_dirs.is_empty() && !debug {
            eprintln!(
                "[django-bolt] Warning: Static files: No valid directories found for {} \
                 and DEBUG=False — not serving /static. Run collectstatic to populate STATIC_ROOT.",
                url_prefix
            );
            None
        } else {
            Some(Arc::new(ScopeConfig {
                url_prefix,
                directories: valid_dirs,
                csp_header: csp_header.clone(),
                cache_control: static_cache_control.clone(),
                mode: ServeMode::Static,
                // Finders only resolve STATICFILES_DIRS / app static dirs and
                // only in development; never used in production or for media.
                django_finders,
            }))
        }
    });

    // Build media files configuration (single directory: MEDIA_ROOT).
    let media_files_config = media_data.and_then(|(url_prefix, directory)| {
        let valid_dirs = canonicalize_serve_dirs(&[(None, directory)], &url_prefix, "Media files");
        if valid_dirs.is_empty() {
            // canonicalize_serve_dirs already warned with the specific path.
            None
        } else {
            Some(Arc::new(ScopeConfig {
                url_prefix,
                directories: valid_dirs,
                csp_header: csp_header.clone(),
                cache_control: media_cache_control.clone(),
                mode: ServeMode::Media,
                django_finders: None,
            }))
        }
    });

    Ok((global_cors_config, static_files_config, media_files_config))
}

/// Give each route without its own CORS config the global config, unless the
/// route skips CORS. `runbolt` and the test client both call this.
pub(crate) fn inject_global_cors(
    metadata: &mut AHashMap<usize, RouteMetadata>,
    global: Option<&CorsConfig>,
) {
    let Some(global) = global else {
        return;
    };
    for route_meta in metadata.values_mut() {
        if route_meta.cors_config.is_none() && !route_meta.skip.contains("cors") {
            route_meta.cors_config = Some(global.clone());
        }
    }
}

/// Register the static and media scopes of `state`.
///
/// Each is mounted under its own `web::scope` so that:
///  1. A single `web::Data<Arc<ScopeConfig>>` per scope carries all
///     per-scope state. One TypeId-keyed app_data lookup per request
///     instead of three, and the two scopes don't collide.
///  2. The route only matches at a `/` segment boundary —
///     `/static/foo` matches, `/staticx/foo` does not.
///
/// Static also falls back to Django's staticfiles finders (debug only) for
/// app static files like admin; media only serves MEDIA_ROOT. Both scopes
/// route to the same `handle_file`; per-scope behaviour (finders fallback,
/// media XSS-disarm, cache visibility) is data on each `ScopeConfig`.
pub(crate) fn configure_file_scopes(cfg: &mut web::ServiceConfig, state: &AppState) {
    for config in [&state.static_files_config, &state.media_files_config]
        .into_iter()
        .flatten()
    {
        let scope_data = web::Data::new(config.clone());
        cfg.service(
            web::scope(&config.url_prefix).app_data(scope_data).service(
                web::resource("/{path:.*}")
                    .route(web::get().to(handle_file))
                    .route(web::head().to(handle_file)),
            ),
        );
    }
}

#[pyfunction]
#[pyo3(signature = (routes, native_routes, no_route=None))]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: Python passes each route as one tuple"
)]
pub fn register_routes(
    py: Python<'_>,
    routes: Vec<(String, String, usize, Py<PyAny>, Py<PyAny>, Py<PyAny>)>,
    native_routes: Vec<crate::native::NativeRouteSpec>,
    no_route: Option<crate::native::NoRouteSpec>,
) -> PyResult<()> {
    let router = crate::native::build_router(py, routes, native_routes, no_route)?;
    GLOBAL_ROUTER
        .set(Arc::new(router))
        .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("Router already initialized"))?;
    Ok(())
}

#[pyfunction]
#[expect(
    clippy::type_complexity,
    reason = "PyO3 wire format: Python passes each WebSocket route as one tuple"
)]
pub fn register_websocket_routes(
    _py: Python<'_>,
    routes: Vec<(String, usize, Py<PyAny>, Option<Py<PyAny>>)>,
) -> PyResult<()> {
    let mut router = WebSocketRouter::new();
    for (path, handler_id, handler, injector) in routes {
        router.register(&path, handler_id, handler, injector)?;
    }
    GLOBAL_WEBSOCKET_ROUTER.set(Arc::new(router)).map_err(|_| {
        pyo3::exceptions::PyRuntimeError::new_err("WebSocket router already initialized")
    })?;
    Ok(())
}

#[pyfunction]
pub fn register_asgi_mounts(py: Python<'_>, mounts: Vec<(String, Py<PyAny>)>) -> PyResult<()> {
    let asgi_mounts = validate_and_sort_asgi_mounts(py, mounts)?;

    GLOBAL_ASGI_MOUNTS.set(Arc::new(asgi_mounts)).map_err(|_| {
        pyo3::exceptions::PyRuntimeError::new_err("ASGI mounts already initialized")
    })?;

    Ok(())
}

#[pyfunction]
pub fn register_middleware_metadata(
    py: Python<'_>,
    metadata: Vec<(usize, Py<PyAny>)>,
) -> PyResult<()> {
    let mut parsed_metadata_map = AHashMap::new();

    for (handler_id, meta) in metadata {
        // Parse Python metadata into typed Rust metadata. Failures abort
        // startup: continuing would serve the route without its configured
        // auth/middleware, which is a silent security downgrade.
        let py_dict = meta.bind(py).cast::<PyDict>().map_err(|e| {
            pyo3::exceptions::PyValueError::new_err(format!(
                "Route metadata for handler {} must be a dict: {}",
                handler_id, e
            ))
        })?;
        let parsed = RouteMetadata::from_python(py_dict, py).map_err(|e| {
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
        parsed_metadata_map.insert(handler_id, parsed);
    }

    ROUTE_METADATA_TEMP.set(parsed_metadata_map).map_err(|_| {
        pyo3::exceptions::PyRuntimeError::new_err("Route metadata already initialized")
    })?;

    Ok(())
}

/// True after this process bound its listener. The kernel accepts
/// connections on the port from that moment.
static SERVER_LISTENING: AtomicBool = AtomicBool::new(false);

/// Tell if `start_server` bound its listener in this process.
///
/// A `runbolt` worker reads this when it stops with an error. The value
/// separates a worker that did not start from a worker that failed later.
#[pyfunction]
pub fn server_listening() -> bool {
    SERVER_LISTENING.load(Ordering::Relaxed)
}

#[pyfunction]
#[pyo3(signature = (dispatch, host, port, compression_config=None, error_renderer=None))]
pub fn start_server(
    py: Python<'_>,
    dispatch: Py<PyAny>,
    host: String,
    port: u16,
    compression_config: Option<Py<PyAny>>,
    error_renderer: Option<Py<PyAny>>,
) -> PyResult<()> {
    if GLOBAL_ROUTER.get().is_none() {
        return Err(pyo3::exceptions::PyRuntimeError::new_err(
            "Routes not registered",
        ));
    }
    if error_renderer.is_some() {
        bolt_core::error::enable_error_info();
    }
    let error_renderer_awaits = bolt_core::error::renderer_awaits(py, error_renderer.as_ref())?;
    // runbolt configured Python logging before this call.
    crate::logging::install(py)?;

    // Read the Django settings ONCE at startup, not per request. The test
    // client reads them with the same function. A bad setting fails here,
    // before the runtime and the loop thread start.
    let config = ServerConfig::from_django_settings(py)?;

    // The startup of Python is complete: the routes are registered, and each
    // lifespan started. Only a server comes here. The test client does not,
    // so the garbage collector of a test process stays as it is.
    py.import("django_bolt._gc")?
        .call_method0("freeze_startup_objects")?;

    // Read the environment variables of the server process before anything
    // starts. runbolt sets most of them from its options. An invalid value
    // raises ImproperlyConfigured.
    //
    // Configure tokio runtime with adequate blocking thread pool for concurrent streaming
    // Default is 512, but with concurrent SSE clients doing blocking operations (time.sleep),
    // we need enough threads to handle simultaneous blocking tasks
    let blocking_threads = env_positive_int(py, "DJANGO_BOLT_BLOCKING_THREADS", 1024usize)?; // Increased default to 1024 for better concurrent streaming support
    let workers = env_positive_int(py, "DJANGO_BOLT_WORKERS", 1usize)?;
    // The idle timeout and the request head timeout of a connection, in seconds.
    let (keep_alive, client_request_timeout) = connection_timeouts(
        env_var(
            py,
            "DJANGO_BOLT_KEEP_ALIVE",
            "an int of 0 or more",
            |_: &u64| true,
        )?,
        env_var(
            py,
            "DJANGO_BOLT_CLIENT_REQUEST_TIMEOUT",
            "an int of 0 or more",
            |_: &u64| true,
        )?,
    );
    // Graceful-shutdown window: how long in-flight connections get
    // to finish after a shutdown signal before being force-closed.
    // The runbolt supervisor sets this to --workers-kill-timeout.
    let shutdown_timeout = env_non_negative_int(py, "DJANGO_BOLT_SHUTDOWN_TIMEOUT", 30u64)?;
    let use_reuse_port = env_flag(py, "DJANGO_BOLT_REUSE_PORT", false)?;
    let backlog = env_non_negative_int(py, "DJANGO_BOLT_BACKLOG", 1024i32)?;
    // The runbolt supervisor binds one SO_REUSEPORT socket for each worker
    // slot before the fork, and keeps it. A worker that stops closes only its
    // own descriptor, so the connections in the queue of the slot stay for the
    // replacement. When a worker owns the only descriptor, the kernel resets
    // them.
    let listen_fd = env_var(
        py,
        "DJANGO_BOLT_LISTEN_FD",
        "an open socket descriptor",
        |fd: &i32| *fd >= 0,
    )?;
    // The supervisor reads one byte from this pipe once the worker serves,
    // and only then stops the worker that it replaces.
    let ready_fd = env_var(
        py,
        "DJANGO_BOLT_READY_FD",
        "an open pipe descriptor",
        |fd: &i32| *fd >= 0,
    )?;

    // Bind before the loop thread starts. If the bind fails after it starts,
    // the process exits while that thread can still attach to Python. An
    // attach after finalization panics, and the release build aborts. The
    // `runbolt --dev` supervisor reads that abort as a signal, not as a
    // failed first start, so it waits for changes and does not exit.
    let listener = match listen_fd {
        Some(fd) => inherited_listener(fd),
        None => bind_listener(&host, port, use_reuse_port, backlog),
    }
    .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Server error: {}", e)))?;
    SERVER_LISTENING.store(true, Ordering::Relaxed);

    let mut runtime_builder = tokio::runtime::Builder::new_multi_thread();
    runtime_builder.max_blocking_threads(blocking_threads);
    // Pin a Python thread state to every tokio thread for its lifetime.
    // Without this, each `Python::attach` from a thread with no cached state
    // creates AND destroys a PyThreadState (PyGILState semantics), and every
    // fresh thread state mmaps/munmaps a 16KiB frame-datastack chunk —
    // measured as exactly one mmap+munmap pair PER REQUEST (~17% of native
    // samples on the sync dispatch path). Pinning makes attach a cheap
    // counter bump reusing the cached state. on_thread_stop tears the state
    // down properly so recycled blocking-pool threads don't leak states.
    runtime_builder.on_thread_start(bolt_core::state::pin_python_thread_state);
    runtime_builder.on_thread_stop(bolt_core::state::unpin_python_thread_state);
    pyo3_async_runtimes::tokio::init(runtime_builder);

    let loop_obj: Py<PyAny> = {
        // Try to use uvloop if available (2-4x faster than asyncio)
        let ev = match py.import("uvloop") {
            Ok(uvloop) => {
                // uvloop available - use it for better performance
                uvloop.call_method0("new_event_loop")?
            }
            Err(_) => {
                // uvloop not available - fall back to standard asyncio
                let asyncio = py.import("asyncio")?;
                asyncio.call_method0("new_event_loop")?
            }
        };
        let locals = pyo3_async_runtimes::TaskLocals::new(ev.clone()).copy_context(py)?;
        let _ = TASK_LOCALS.set(locals);
        ev.unbind()
    };
    std::thread::spawn(move || {
        Python::attach(|py| {
            let asyncio = py.import("asyncio").expect("import asyncio");
            let ev = loop_obj.bind(py);
            let _ = asyncio.call_method1("set_event_loop", (ev.as_any(),));
            let _ = ev.call_method0("run_forever");
        });
    });

    let max_payload_size = config.max_payload_size;
    let max_header_size = config.max_header_size;
    let mut metadata = ROUTE_METADATA_TEMP.get().cloned().unwrap_or_default();
    inject_global_cors(&mut metadata, config.global_cors_config.as_ref());
    // Read each access-log logger and its levels once, before workers start.
    let access_loggers = bolt_core::access_log::read_access_loggers(
        py,
        metadata
            .values_mut()
            .map(|meta| &mut meta.access_log_filter),
    )?;
    // A logger counts only when a route writes to it. A route with no
    // metadata writes to django.server. The no-route route writes the 404
    // and the 405 of a path with no route.
    let router = GLOBAL_ROUTER.get().expect("checked at the start");
    let access_log_enabled = bolt_core::access_log::access_log_on(
        &access_loggers,
        router
            .handler_ids()
            .iter()
            .copied()
            .chain(router.no_route().map(|route| route.handler_id))
            .map(|id| {
                metadata
                    .get(&id)
                    .map_or(0, |meta| meta.access_log_filter.logger)
            }),
    );
    let access_loggers = if access_log_enabled {
        access_loggers
    } else {
        Vec::new()
    };
    let route_metadata = Arc::new(RouteMetadataStore::from_map(metadata));

    let global_compression_config = match compression_config {
        Some(config_py) => Some(Arc::new(Python::attach(|py| {
            CompressionConfig::from_python_dict(config_py.bind(py))
        })?)),
        None => None,
    };

    let app_state = Arc::new(AppState {
        dispatch,
        debug: config.debug,
        max_payload_size: config.max_payload_size,
        max_param_length: config.max_param_length,
        asgi_mount_timeout: config.asgi_mount_timeout,
        native_route_timeout: config.native_route_timeout,
        stream_config: config.stream_config,
        global_cors_config: config.global_cors_config,
        global_compression_config: global_compression_config.clone(),
        trusted_proxies: config.trusted_proxies,
        rate_limiters: Arc::new(RateLimiters::new(config.rate_limit_ipv6_prefix)),
        router: Arc::clone(GLOBAL_ROUTER.get().expect("checked at the start")),
        route_metadata,
        asgi_mounts: GLOBAL_ASGI_MOUNTS.get().cloned().unwrap_or_default(),
        extensions: {
            let mut extensions = http::Extensions::new();
            extensions.insert(config.ws_config);
            if let Some(mounts) = bolt_mcp::GLOBAL_MCP_MOUNTS.get() {
                extensions.insert(Arc::clone(mounts));
            }
            extensions
        },
        static_files_config: config.static_files_config,
        media_files_config: config.media_files_config,
        access_loggers,
        error_renderer,
        error_renderer_awaits,
        script_name: config.script_name,
    });

    py.detach(|| {
        aw::rt::System::new()
            .block_on(async move {
                {
                    let server = HttpServer::new(move || {
                        // Actix runs this factory once on every worker thread,
                        // inside that worker's runtime: bind the thread's own
                        // WorkerLoop here so async dispatch never crosses threads.
                        // Pin a Python thread state to this worker thread for its
                        // lifetime. Without it every `Python::attach` creates and
                        // destroys a PyThreadState, and a fresh thread state
                        // mmaps/munmaps a 16KiB frame-datastack chunk: one
                        // mmap+munmap syscall pair per request. Worker threads
                        // live for the process, so the state is never torn down.
                        bolt_core::state::pin_python_thread_state();
                        Python::attach(bolt_loop::bind_thread_loop).unwrap_or_else(|e| {
                            panic!("failed to create the worker asyncio loop: {e}")
                        });
                        let mut app = App::new()
                            .app_data(web::Data::new(app_state.clone()))
                            .app_data(web::PayloadConfig::new(max_payload_size)) // Configure max request body size from BOLT_MAX_UPLOAD_SIZE
                            // MergeOnly: only normalize // -> / (not trailing slashes)
                            // Trailing slash redirects are handled in handler.rs on 404
                            .wrap(crate::normalize::MergeSlashes::new(max_header_size))
                            .wrap(CorsMiddleware::new()) // Add CORS headers to all responses
                            .wrap(CompressionMiddleware::new()); // Respects Content-Encoding: identity from skip_compression

                        // Register WebSocket routes BEFORE the catch-all handler
                        // We iterate through all registered WebSocket paths and add explicit routes
                        if let Some(ws_router) = GLOBAL_WEBSOCKET_ROUTER.get() {
                            for path in ws_router.get_all_paths() {
                                app = app.route(&path, web::get().to(websocket_upgrade_handler));
                            }
                        }

                        // Register static & media handlers (if configured via Django settings).
                        // Each is mounted under its own `web::scope` so that:
                        //  1. A single `web::Data<Arc<ScopeConfig>>` per scope carries all
                        //     per-scope state. One TypeId-keyed app_data lookup per request
                        //     instead of three, and the two scopes don't collide.
                        //  2. The route only matches at a `/` segment boundary —
                        //     `/static/foo` matches, `/staticx/foo` does not.
                        // Static also falls back to Django's staticfiles finders (debug only)
                        // for app static files like admin; media only serves MEDIA_ROOT.
                        // Both scopes route to the same `handle_file`; per-scope
                        // behaviour (finders fallback, media XSS-disarm, cache
                        // visibility) is data on each `ScopeConfig`.
                        app = app.configure(|cfg| configure_file_scopes(cfg, &app_state));

                        // The default service takes each request that no WebSocket
                        // route and no file scope took. It sends a request with
                        // `Upgrade: websocket` to `upgrade_request_handler`: a
                        // handshake with no WebSocket route, or an HTTP request that
                        // has the header. A catch-all route with a guard would do
                        // the same, but Actix would then match its pattern against
                        // the path of each request.
                        // Granian pattern: select handler variant at registration time.
                        // serve_request::<false> has zero access-logging instructions (compiler eliminated).
                        if access_log_enabled {
                            app.default_service(web::to(serve_request::<true>))
                        } else {
                            app.default_service(web::to(serve_request::<false>))
                        }
                    })
                    .keep_alive(keep_alive)
                    // Multi-write responses (streaming, SSE, ASGI mounts) hit
                    // the Nagle + delayed-ACK 40 ms stall without TCP_NODELAY.
                    .on_connect(|conn, _ext| {
                        if let Some(stream) = conn.downcast_ref::<actix_web::rt::net::TcpStream>()
                            && let Err(err) = stream.set_nodelay(true) {
                                eprintln!(
                                    "[django-bolt] Failed to set TCP_NODELAY on connection: {err}"
                                );
                            }
                    })
                    // A read-side EOF while a handler runs is a client that
                    // went away. Drop the handler, so ASGI mounts get
                    // `http.disconnect` (same as hyper/uvicorn).
                    .h1_allow_half_closed(false)
                    .client_request_timeout(client_request_timeout)
                    // Signals are handled by our own task below (WebSocket
                    // drain must run before the Actix graceful stop).
                    .disable_signals()
                    .shutdown_timeout(shutdown_timeout)
                    .workers(workers);

                    let mut server = server
                        .listen(listener)
                        .map_err(std::io::Error::other)?
                        .run();

                    // Custom shutdown sequencing (Actix signals disabled above):
                    // 1. close WebSocket connections with 1012 Service Restart so
                    //    clients reconnect to a healthy worker, and cancel the
                    //    running MCP tasks (a graceful stop waits, bounded, for
                    //    their coroutines to end),
                    // 2. graceful Actix stop (drain in-flight HTTP up to
                    //    shutdown_timeout). SIGTERM drains gracefully;
                    //    SIGINT/SIGQUIT stop immediately (Actix's default
                    //    per-signal semantics).
                    let handle = server.handle();
                    aw::rt::spawn(async move {
                        let graceful = wait_for_shutdown_signal().await;
                        bolt_websocket::begin_drain();
                        // MCP tasks are no HTTP requests, so the Actix drain
                        // does not wait for them. Cancel them while the worker
                        // loops still run, so their cleanup code runs.
                        bolt_mcp::cancel_running_tasks();
                        if graceful {
                            let deadline =
                                std::time::Instant::now() + std::time::Duration::from_secs(5);
                            while bolt_mcp::running_task_bodies() > 0
                                && std::time::Instant::now() < deadline
                            {
                                tokio::time::sleep(std::time::Duration::from_millis(25)).await;
                            }
                            // The 1012 close is delivered by each actor's
                            // drain-watch poll tick; stopping Actix immediately
                            // races it and can tear connections down with a
                            // bare FIN before the close frame is written. Wait
                            // (bounded) for the actors to finish closing, plus
                            // a small margin for the final frame flush.
                            let deadline =
                                std::time::Instant::now() + std::time::Duration::from_secs(5);
                            while bolt_websocket::ACTIVE_WS_CONNECTIONS
                                .load(std::sync::atomic::Ordering::Relaxed)
                                > 0
                                && std::time::Instant::now() < deadline
                            {
                                tokio::time::sleep(std::time::Duration::from_millis(25)).await;
                            }
                            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                        }
                        if graceful {
                            // Stop accepting first, and let the workers take
                            // the connections that the accept thread already
                            // handed them. Actix drops those on a graceful
                            // stop, with no response. The connections in the
                            // queue of a slot socket stay for the replacement.
                            handle.pause().await;
                            tokio::time::sleep(PAUSE_BEFORE_STOP).await;
                        }
                        handle.stop(graceful).await;
                    });

                    // Actix starts the workers and the accept thread on the
                    // first poll of the server. Its first `Pending` means the
                    // services are built, the socket is registered and the
                    // accept thread runs: only then tell the supervisor that
                    // this worker serves, so the worker it replaces stops.
                    // A start that fails returns an error and signals nothing.
                    use std::future::Future as _;
                    let mut ready_fd = ready_fd;
                    let served = std::future::poll_fn(|cx| {
                        let polled = std::pin::Pin::new(&mut server).poll(cx);
                        if polled.is_pending()
                            && let Some(fd) = ready_fd.take()
                        {
                            signal_ready(fd);
                        }
                        polled
                    })
                    .await;
                    // The lanes close their database connections and stop
                    // before Python exits.
                    let busy = bolt_core::lane::shutdown();
                    if busy > 0 {
                        eprintln!(
                            "[django-bolt] {busy} request lane(s) did not stop in time; they do not close their database connections"
                        );
                    }
                    served
                }
            })
            .map_err(|e| std::io::Error::other(format!("{:?}", e)))
    })
    .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Server error: {}", e)))?;

    Ok(())
}

/// The time between the end of accepting and a graceful stop. The accept
/// thread handles the pause on its own thread, and a worker takes a handed
/// connection on its next poll; both take far less than this.
const PAUSE_BEFORE_STOP: std::time::Duration = std::time::Duration::from_millis(200);

/// A copy of the listening socket that the supervisor bound before the fork.
///
/// The process owns the copy. The supervisor keeps its own descriptor, so
/// neither one closes the descriptor of the other.
#[cfg(unix)]
fn inherited_listener(fd: i32) -> std::io::Result<std::net::TcpListener> {
    use std::os::fd::{FromRawFd, OwnedFd};
    // SAFETY: runbolt detaches this descriptor from its Python socket before it
    // starts the server, so the server is its only owner and closes it once.
    let owned = unsafe { OwnedFd::from_raw_fd(fd) };
    let listener = std::net::TcpListener::from(owned);
    listener.set_nonblocking(true)?;
    Ok(listener)
}

#[cfg(not(unix))]
fn inherited_listener(_fd: i32) -> std::io::Result<std::net::TcpListener> {
    Err(std::io::Error::other(
        "an inherited socket needs a Unix platform",
    ))
}

/// Write one byte to the readiness pipe of the supervisor and close it. A
/// failure only delays the stop of the replaced worker to the timeout of the
/// supervisor, so it is reported and not raised.
#[cfg(unix)]
fn signal_ready(fd: i32) {
    use std::io::Write;
    use std::os::fd::FromRawFd;
    // SAFETY: runbolt opened this pipe for this worker alone; the worker
    // writes to it once, here, and closes it.
    let mut pipe = unsafe { std::fs::File::from_raw_fd(fd) };
    if let Err(err) = pipe.write_all(b"1") {
        eprintln!("[django-bolt] Failed to tell the supervisor that the worker serves: {err}");
    }
}

#[cfg(not(unix))]
fn signal_ready(_fd: i32) {}

/// Bind one SO_REUSEPORT socket for a slot of `runbolt`'s supervisor, by the
/// rules a worker that binds its own socket uses (`resolve_bind_addr`), and
/// return its descriptor, which the caller owns.
#[cfg(unix)]
#[pyfunction]
pub fn bind_slot_listener(host: &str, port: u16, backlog: i32) -> PyResult<i32> {
    use std::os::fd::IntoRawFd;
    Ok(bind_listener(host, port, true, backlog)?.into_raw_fd())
}

/// Bind the non-blocking server listener. socket2 gives control of the backlog.
fn bind_listener(
    host: &str,
    port: u16,
    use_reuse_port: bool,
    backlog: i32,
) -> std::io::Result<std::net::TcpListener> {
    let addr = resolve_bind_addr(host, port)?;
    let socket = Socket::new(Domain::for_address(addr), Type::STREAM, Some(Protocol::TCP))?;
    socket.set_reuse_address(true)?;

    // Only set SO_REUSEPORT when explicitly requested (multi-process mode)
    #[cfg(not(target_os = "windows"))]
    if use_reuse_port {
        socket.set_reuse_port(true)?;
    }

    socket.bind(&addr.into())?;
    socket.listen(backlog)?;
    let listener: std::net::TcpListener = socket.into();
    listener.set_nonblocking(true)?;
    Ok(listener)
}

/// Wait for a shutdown signal. Returns `true` for graceful shutdown (SIGTERM)
/// and `false` for immediate shutdown (SIGINT/SIGQUIT), mirroring
/// actix-server's default per-signal semantics.
#[cfg(unix)]
async fn wait_for_shutdown_signal() -> bool {
    use tokio::signal::unix::{SignalKind, signal};

    // If a handler cannot be installed, log it and never resolve that arm:
    // the remaining signals still work, and the OS default disposition was
    // already replaced only for successfully-installed handlers.
    async fn recv_or_pending(sig: std::io::Result<tokio::signal::unix::Signal>, name: &str) {
        match sig {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(e) => {
                eprintln!(
                    "[django-bolt] Failed to install {} handler: {}; graceful shutdown for this signal is disabled",
                    name, e
                );
                std::future::pending::<()>().await;
            }
        }
    }

    tokio::select! {
        _ = recv_or_pending(signal(SignalKind::terminate()), "SIGTERM") => true,
        _ = recv_or_pending(signal(SignalKind::interrupt()), "SIGINT") => false,
        _ = recv_or_pending(signal(SignalKind::quit()), "SIGQUIT") => false,
    }
}

#[cfg(not(unix))]
async fn wait_for_shutdown_signal() -> bool {
    if let Err(e) = tokio::signal::ctrl_c().await {
        eprintln!(
            "[django-bolt] Failed to install Ctrl-C handler: {}; graceful shutdown is disabled",
            e
        );
        std::future::pending::<()>().await;
    }
    false
}

/// The default idle timeout and request head timeout in seconds.
///
/// The idle timeout must be longer than the upstream idle timeout of a proxy.
/// nginx and AWS ALB use 60 s. A shorter value lets the proxy send a request
/// on a connection that Bolt closes, and the client gets 502.
const DEFAULT_KEEP_ALIVE_SECONDS: u64 = 75;
const DEFAULT_CLIENT_REQUEST_TIMEOUT_SECONDS: u64 = 5;

/// Make the keep-alive setting and the request head timeout from the values in seconds.
///
/// No value gives the default. 0 turns the timeout off. Then an idle connection
/// stays open until the client or the OS closes it, and a request head can take
/// any time. Actix ends the head timeout when the head is complete. Thus it
/// does not apply to the body, the response, or WebSocket traffic.
fn connection_timeouts(
    keep_alive: Option<u64>,
    client_request_timeout: Option<u64>,
) -> (KeepAlive, Duration) {
    let keep_alive = match keep_alive.unwrap_or(DEFAULT_KEEP_ALIVE_SECONDS) {
        0 => KeepAlive::Os,
        seconds => KeepAlive::Timeout(Duration::from_secs(seconds)),
    };
    let client_request_timeout = Duration::from_secs(
        client_request_timeout.unwrap_or(DEFAULT_CLIENT_REQUEST_TIMEOUT_SECONDS),
    );
    (keep_alive, client_request_timeout)
}

/// Return true when the request has `Upgrade: websocket`, with any method.
///
/// actix-http reads the body of such a request up to EOF, unless the body is
/// chunked. `handle_request` would wait for that EOF. The test is the same
/// test as in actix-http.
#[inline]
fn has_websocket_upgrade_header(headers: &actix_web::http::header::HeaderMap) -> bool {
    headers
        .get_all(actix_web::http::header::UPGRADE)
        .any(|value| {
            value
                .to_str()
                .is_ok_and(|value| value.trim().eq_ignore_ascii_case("websocket"))
        })
}

/// The default service: serve a request that no WebSocket route and no file
/// scope took.
///
/// A request with no `Upgrade: websocket` pays one header lookup here. The
/// future of the other requests is in a box, so it adds no size to this one.
async fn serve_request<const ACCESS_LOG: bool>(
    req: HttpRequest,
    payload: web::Payload,
    state: web::Data<Arc<AppState>>,
) -> HttpResponse {
    if has_websocket_upgrade_header(req.headers()) {
        return Box::pin(upgrade_request_handler::<ACCESS_LOG>(req, payload, state))
            .await
            .unwrap_or_else(HttpResponse::from_error);
    }
    handle_request::<ACCESS_LOG>(req, payload, state).await
}

/// Handler for WebSocket upgrade requests
/// This is registered as a service and checks against the WebSocket router
pub async fn websocket_upgrade_handler(
    req: HttpRequest,
    stream: web::Payload,
    state: web::Data<Arc<AppState>>,
) -> actix_web::Result<HttpResponse> {
    // Check if this is a WebSocket upgrade request
    if !is_websocket_upgrade(&req) {
        return Ok(HttpResponse::BadRequest().body("Not a WebSocket upgrade request"));
    }

    let path = req.path();

    // Normalize trailing slash for consistent matching
    // WebSocket clients typically don't follow redirects, so we normalize server-side
    let normalized_path = if path.len() > 1 && path.ends_with('/') {
        &path[..path.len() - 1]
    } else {
        path
    };

    // Look up in global WebSocket router. Each form of a `%XX` escape matches,
    // as for an HTTP route.
    let route_path = normalize_request_path(normalized_path);
    if let Some(ws_router) = GLOBAL_WEBSOCKET_ROUTER.get()
        && let Some((route, path_params)) = ws_router.find(&route_path)
    {
        let (handler, injector) = Python::attach(|py| {
            (
                route.handler.clone_ref(py),
                route.injector.as_ref().map(|i| i.clone_ref(py)),
            )
        });
        // Pass AppState to WebSocket handler for CORS validation and connection tracking
        return handle_websocket_upgrade(
            req,
            stream,
            WsTarget::Route {
                handler,
                handler_id: route.handler_id,
                path_params,
                injector,
            },
            state.get_ref().clone(),
        )
        .await;
    }

    // No WebSocket route matched. Try a mounted ASGI app, as the HTTP path does.
    if let Some(mount) = find_websocket_mount(state.get_ref(), normalized_path) {
        let app = Python::attach(|py| mount.app.clone_ref(py));
        let mount_prefix = mount.prefix.clone();
        return handle_websocket_upgrade(
            req,
            stream,
            WsTarget::AsgiMount { app, mount_prefix },
            state.get_ref().clone(),
        )
        .await;
    }

    // RFC 6455 section 4.2.2: refuse the handshake with an HTTP status.
    // actix-http reads the body of the request up to EOF, so the next request
    // has no known start. The response closes the connection.
    Ok(HttpResponse::NotFound()
        .force_close()
        .body("WebSocket endpoint not found"))
}

/// Make the body of an HTTP request that has `Upgrade: websocket`.
///
/// actix-http gives a chunked body as it is. For each other body, it ignores
/// `Content-Length` and reads up to EOF. The body then ends after
/// `Content-Length` bytes (RFC 9112 section 6.3), or at once with no length.
fn framed_payload(req: &HttpRequest, stream: web::Payload) -> web::Payload {
    use actix_web::FromRequest;
    use actix_web::error::PayloadError;
    use actix_web::http::header::{CONTENT_LENGTH, TRANSFER_ENCODING};
    use futures_util::StreamExt;

    let is_chunked = req.version() == actix_web::http::Version::HTTP_11
        && req
            .headers()
            .get(TRANSFER_ENCODING)
            .and_then(|value| value.to_str().ok())
            .is_some_and(|value| value.trim().eq_ignore_ascii_case("chunked"));
    if is_chunked {
        return stream;
    }
    // actix-http refused the request when its Content-Length is not valid.
    let length = req
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.trim().parse::<u64>().ok())
        .unwrap_or(0);
    let body =
        futures_util::stream::unfold((stream, length), |(mut stream, remaining)| async move {
            if remaining == 0 {
                return None;
            }
            match stream.next().await {
                Some(Ok(mut chunk)) => {
                    // The bytes after the body are not part of this request.
                    chunk.truncate(usize::try_from(remaining).unwrap_or(usize::MAX));
                    let remaining = remaining - chunk.len() as u64;
                    Some((Ok(chunk), (stream, remaining)))
                }
                Some(Err(err)) => Some((Err(err), (stream, 0))),
                None => Some((Err(PayloadError::Incomplete(None)), (stream, 0))),
            }
        })
        // A reader can poll the body again after its end, as the multipart
        // reader does. `unfold` panics on that poll, and `fuse` gives the end again.
        .fuse();
    let mut payload: actix_web::dev::Payload = actix_web::dev::Payload::Stream {
        payload: Box::pin(body),
    };
    web::Payload::from_request(req, &mut payload)
        .into_inner()
        .expect("the Payload extractor cannot fail")
}

/// Serve a request with `Upgrade: websocket` that no WebSocket route took.
///
/// A WebSocket handshake goes to `websocket_upgrade_handler`. It finds the
/// route of a path with a trailing slash, or a mounted ASGI app, or it answers
/// 404. Each other request is an HTTP request, and the server ignores the
/// Upgrade header (RFC 9110 section 7.8). Examples are an HTTP/1.0 request, a
/// POST, and a request with no `Connection: upgrade`. actix-http closes the
/// connection after the response, because it cannot find the next request.
async fn upgrade_request_handler<const ACCESS_LOG: bool>(
    req: HttpRequest,
    stream: web::Payload,
    state: web::Data<Arc<AppState>>,
) -> actix_web::Result<HttpResponse> {
    if req.method() == actix_web::http::Method::GET && is_websocket_upgrade(&req) {
        return websocket_upgrade_handler(req, stream, state).await;
    }
    let payload = framed_payload(&req, stream);
    Ok(handle_request::<ACCESS_LOG>(req, payload, state).await)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::IpAddr;

    #[test]
    fn connection_timeouts_default_to_75_and_5_seconds() {
        assert_eq!(
            connection_timeouts(None, None),
            (
                KeepAlive::Timeout(Duration::from_secs(75)),
                Duration::from_secs(5)
            )
        );
    }

    #[test]
    fn connection_timeouts_of_0_turn_the_timeouts_off() {
        assert_eq!(
            connection_timeouts(Some(0), Some(0)),
            (KeepAlive::Os, Duration::ZERO)
        );
        assert_eq!(
            connection_timeouts(Some(75), Some(1)),
            (
                KeepAlive::Timeout(Duration::from_secs(75)),
                Duration::from_secs(1)
            )
        );
    }

    #[test]
    fn without_script_name_removes_a_whole_leading_segment_only() {
        let myapp = Some("/myapp");
        assert_eq!(without_script_name("/myapp/static/", myapp), "/static/");
        assert_eq!(
            without_script_name("/myapp/static/", Some("/myapp/")),
            "/static/"
        );
        assert_eq!(without_script_name("/a/b/media/", Some("/a/b")), "/media/");
        assert_eq!(
            without_script_name("/myapp//static/", Some("/myapp//")),
            "/static/"
        );
        assert_eq!(without_script_name("/myapp//", Some("/myapp//")), "/");
        assert_eq!(without_script_name("/myapp/", myapp), "/");
        assert_eq!(
            without_script_name("/myappx/static/", myapp),
            "/myappx/static/"
        );
        assert_eq!(without_script_name("/static/", myapp), "/static/");
        assert_eq!(without_script_name("/myapp", myapp), "/myapp");
        assert_eq!(without_script_name("/static/", Some("/")), "/static/");
        assert_eq!(
            without_script_name("/myapp/static/", None),
            "/myapp/static/"
        );
        assert_eq!(
            without_script_name("https://cdn.example.com/static/", myapp),
            "https://cdn.example.com/static/"
        );
    }

    fn bound_ip(host: &str) -> std::io::Result<IpAddr> {
        Ok(bind_listener(host, 0, false, 8)?.local_addr()?.ip())
    }

    #[test]
    fn bind_listener_binds_an_ip_address() {
        assert_eq!(bound_ip("127.0.0.1").unwrap(), IpAddr::from([127, 0, 0, 1]));
    }

    #[test]
    fn bind_listener_binds_an_ipv6_address_in_brackets() {
        assert_eq!(
            bound_ip("[::1]").unwrap(),
            IpAddr::from(std::net::Ipv6Addr::LOCALHOST)
        );
    }

    #[test]
    fn bind_listener_binds_the_ipv4_loopback_for_localhost() {
        assert_eq!(bound_ip("localhost").unwrap(), IpAddr::from([127, 0, 0, 1]));
    }

    #[test]
    fn bind_listener_fails_for_a_host_with_no_address() {
        // RFC 6761: a name under .invalid never resolves.
        let err = bound_ip("bolt-test.invalid").unwrap_err();
        assert!(err.to_string().contains("bolt-test.invalid"), "{err}");
    }
}
