use ahash::{AHashMap, AHashSet};
use matchit::{InsertError, Match, Params, Router as MatchRouter};
use pyo3::prelude::*;
use std::borrow::Cow;

/// The path params of a match. Each name borrows from the router. Each value
/// borrows from the path, unless it has a `%` escape.
pub type PathParams<'a> = AHashMap<&'a str, Cow<'a, str>>;

/// Lookup result type that indicates whether path params exist
/// For static routes, params is always None (avoiding allocation)
/// For dynamic routes, params holds the params of the radix tree. They borrow
/// from the router and the path, so a lookup does not allocate.
pub enum RouteMatch<'r, 'p> {
    Static(&'r Route),
    Dynamic(&'r Route, Params<'r, 'p>),
}

impl<'r, 'p> RouteMatch<'r, 'p> {
    /// Get the route handler
    #[inline]
    pub fn route(&self) -> &'r Route {
        match self {
            RouteMatch::Static(r) => r,
            RouteMatch::Dynamic(r, _) => r,
        }
    }

    /// Decompose into the route reference (with the router's lifetime — 'static
    /// for the global router) and the decoded path params. Lets the request handler
    /// defer the handler `clone_ref` into the main GIL block instead of paying
    /// an extra `Python::attach` per request.
    #[inline]
    pub fn into_parts(self) -> (&'r Route, Option<PathParams<'p>>)
    where
        'r: 'p,
    {
        match self {
            RouteMatch::Static(r) => (r, None),
            RouteMatch::Dynamic(r, params) => {
                let mut decoded = PathParams::with_capacity(params.len());
                for (name, value) in params.iter() {
                    decoded.insert(name, decode_path_param(value));
                }
                (r, Some(decoded))
            }
        }
    }

    /// Get handler_id
    #[inline]
    pub fn handler_id(&self) -> usize {
        self.route().handler_id
    }
}

/// Route handler with metadata
/// Used for both static and dynamic routes
#[repr(C)]
pub struct Route {
    pub handler: Py<PyAny>,
    /// Per-route bound async dispatch: `partial(api._dispatch, handler, handler_id=id)`.
    /// The hot path calls it with just `(request,)` — no per-request 3-tuple
    /// of argument conversions and no handler clone_ref (PyO3 call-args
    /// machinery measured at ~12% of native samples on the sync path).
    pub dispatch: Py<PyAny>,
    /// Per-route bound sync dispatch (same shape as `dispatch`).
    pub dispatch_sync: Py<PyAny>,
    pub handler_id: usize, // Store handler_id for middleware metadata lookup
    /// Set for a native route: the request goes to this handler, not to Python.
    /// `handler` then holds the capsule, which keeps the handler alive.
    pub native: Option<NativeHandler>,
}

/// The handler id of every native route. Native routes have no route
/// metadata, and no Python or WebSocket route has this id, so a lookup by it
/// finds nothing.
pub const NATIVE_HANDLER_ID: usize = usize::MAX;

/// A handler from a `bolt_native_abi` capsule, checked at registration.
#[derive(Clone, Copy)]
pub struct NativeHandler {
    pub handler: &'static bolt_native_abi::HandlerV1,
    pub call: bolt_native_abi::CallFn,
}

/// Check if a path contains any path parameters (dynamic segments)
/// Returns true if path contains {param} patterns
/// OPTIMIZATION: #[inline(always)] - very small function called during registration
#[inline(always)]
fn is_static_path(path: &str) -> bool {
    !path.contains('{')
}

/// Convert FastAPI-style paths like /items/{id} and /files/{path:path}
/// Matchit uses the same {param} syntax as FastAPI, but uses *path for catch-all
pub fn convert_path(path: &str) -> String {
    let mut result = String::with_capacity(path.len());
    let mut chars = path.chars().peekable();

    while let Some(ch) = chars.next() {
        if ch == '{' {
            result.push(ch);
            let mut param = String::new();
            let mut closed = false;

            // Collect parameter name and optional type
            while let Some(&next_ch) = chars.peek() {
                if next_ch == '}' {
                    chars.next(); // consume '}'
                    closed = true;
                    break;
                }
                param.push(chars.next().unwrap());
            }

            // Keep the name. {name:path} becomes the matchit catch-all {*name}.
            let (name, type_) = param.split_once(':').unwrap_or((&param, ""));
            if type_ == "path" {
                result.push('*');
            }
            result.push_str(name);
            // A `{` with no `}` stays open, so that matchit refuses the path.
            if closed {
                result.push('}');
            }
        } else {
            result.push(ch);
        }
    }

    result
}

/// A byte that a URL path holds with no escape: RFC 3986 `pchar`.
/// The `/` between segments and the `%` of an escape are not in this set.
#[inline]
fn is_plain_path_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || b"-._~!$&'()*+,;=:@".contains(&byte)
}

/// The byte of the `%XX` escape at the start of `bytes`, if there is one.
#[inline]
fn escape_byte(bytes: &[u8]) -> Option<u8> {
    if bytes.first() != Some(&b'%') {
        return None;
    }
    Some((hex_digit(bytes.get(1))? << 4) | hex_digit(bytes.get(2))?)
}

/// Write `byte` in the one form that the router compares: the byte itself if
/// a path holds it with no escape, else a `%XX` escape with upper-case digits.
#[inline]
fn push_path_byte(path: &mut String, byte: u8) {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    if is_plain_path_byte(byte) {
        path.push(byte as char);
    } else {
        path.push('%');
        path.push(HEX[usize::from(byte >> 4)] as char);
        path.push(HEX[usize::from(byte & 15)] as char);
    }
}

/// Write a route path in the form that the router compares. A client sends
/// each byte that a URL path cannot hold, such as a space or a byte of a
/// non-ASCII character, as a `%XX` escape. Thus the route path gets these
/// escapes. A `%` in the route path gets the form that
/// `normalize_request_path` gives to a `%` in a request path. A `{param}`
/// stays as it is.
pub fn encode_route_path(path: &str) -> Cow<'_, str> {
    if path
        .bytes()
        .all(|byte| is_plain_path_byte(byte) || matches!(byte, b'/' | b'{' | b'}'))
    {
        return Cow::Borrowed(path);
    }
    let mut encoded = String::with_capacity(path.len() + 8);
    let mut in_param = false;
    let mut utf8 = [0u8; 4];
    let mut rest = path;
    while let Some(ch) = rest.chars().next() {
        match ch {
            '{' => in_param = true,
            '}' => in_param = false,
            '%' if !in_param => {
                // A `%` that starts no escape is a literal `%`.
                let escape = escape_byte(rest.as_bytes());
                push_path_byte(&mut encoded, escape.unwrap_or(b'%'));
                rest = &rest[if escape.is_some() { 3 } else { 1 }..];
                continue;
            }
            _ if !in_param && ch != '/' && !(ch.is_ascii() && is_plain_path_byte(ch as u8)) => {
                for byte in ch.encode_utf8(&mut utf8).bytes() {
                    push_path_byte(&mut encoded, byte);
                }
                rest = &rest[ch.len_utf8()..];
                continue;
            }
            _ => {}
        }
        encoded.push(ch);
        rest = &rest[ch.len_utf8()..];
    }
    Cow::Owned(encoded)
}

/// Write a request path in the form that the router compares.
///
/// RFC 3986 section 6.2.2.1: the letter case of the two digits of an escape
/// has no meaning, so `%c3` becomes `%C3`. Section 6.2.2.2: an escape of an
/// unreserved character is that character, so `%61` becomes `a`. Django
/// decodes each escape before it matches a URL. Thus an escape of each other
/// character that a path holds with no escape, such as `%3A`, becomes that
/// character too. `%2F` and `%25` stay: an escaped `/` does not split a
/// segment, and a path param decodes one time. A `%` that starts no escape is
/// a literal `%`, as in Python `unquote`, and becomes `%25`. Thus each `%` of
/// the result starts an escape, and a second call changes nothing.
///
/// A path with no `%` is the common case. It stays borrowed, and so does a
/// path where each escape has this form already.
#[inline]
pub fn normalize_request_path(path: &str) -> Cow<'_, str> {
    if memchr::memchr(b'%', path.as_bytes()).is_none() {
        return Cow::Borrowed(path);
    }
    normalize_path_escapes(path)
}

/// Out of line, so that the `%` check of `normalize_request_path` inlines.
#[inline(never)]
fn normalize_path_escapes(path: &str) -> Cow<'_, str> {
    let bytes = path.as_bytes();
    let mut normalized: Option<String> = None;
    // `path[..copied]` is in `normalized` in its new form.
    let mut copied = 0;
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'%' {
            i += 1;
            continue;
        }
        let escape = escape_byte(&bytes[i..]);
        let len = if escape.is_some() { 3 } else { 1 };
        let in_form = escape.is_some_and(|byte| {
            !is_plain_path_byte(byte)
                && !bytes[i + 1].is_ascii_lowercase()
                && !bytes[i + 2].is_ascii_lowercase()
        });
        if !in_form {
            let out = normalized.get_or_insert_with(|| String::with_capacity(path.len() + 2));
            out.push_str(&path[copied..i]);
            push_path_byte(out, escape.unwrap_or(b'%'));
            copied = i + len;
        }
        i += len;
    }
    match normalized {
        Some(mut out) => {
            out.push_str(&path[copied..]);
            Cow::Owned(out)
        }
        None => Cow::Borrowed(path),
    }
}

/// Per-method router combining static (O(1) HashMap) and dynamic (radix tree) routing
/// Inspired by Elysia's router optimization that separates static from dynamic routes
struct MethodRouter {
    /// O(1) lookup for static routes (e.g., /users, /health, /api/items)
    /// These routes have no path parameters and can use exact string matching
    static_routes: AHashMap<String, Route>,

    /// Radix tree for dynamic routes (e.g., /users/{id}, /posts/{id}/comments)
    /// Only used when static lookup fails
    dynamic_router: MatchRouter<Route>,

    /// The path as written of each dynamic route, by its matchit path.
    dynamic_paths: DynamicPaths,
}

impl MethodRouter {
    fn new() -> Self {
        MethodRouter {
            static_routes: AHashMap::new(),
            dynamic_router: MatchRouter::new(),
            dynamic_paths: DynamicPaths::default(),
        }
    }

    /// Whether the method has a route on any path.
    fn has_routes(&self) -> bool {
        !self.static_routes.is_empty() || !self.dynamic_paths.is_empty()
    }
}

/// Whether Bolt can route the method on some path. A method token is case
/// sensitive (RFC 9110 section 9.1), so `get` is not `GET`. Bolt has no route
/// for `TRACE` or `CONNECT`.
#[inline]
pub fn is_routable_method(method: &str) -> bool {
    matches!(
        method,
        "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | "HEAD" | "OPTIONS" | "QUERY"
    )
}

/// The path as written of each route in a matchit tree, by its matchit path.
/// Only registration reads it: an error names the earlier route of a conflict.
pub type DynamicPaths = AHashMap<String, String>;

const CONFLICT_FIX: &str =
    "Keep one of the two routes, or add a fixed segment before the parameter in one path.";

/// The error for a second route at the method and path of a route.
pub fn already_registered(method: &str, path: &str) -> PyErr {
    route_error(method, path, "is already registered")
}

fn route_error(method: &str, path: &str, problem: &str) -> PyErr {
    pyo3::exceptions::PyValueError::new_err(format!(
        "Failed to register route: {method} {path} {problem}"
    ))
}

/// Insert the route `method path` (as written) into a matchit tree. `encoded`
/// is the path in the form of `encode_route_path`. On an error, the message
/// names the route, and for a conflict also the earlier route.
pub fn insert_dynamic<T>(
    tree: &mut MatchRouter<T>,
    paths: &mut DynamicPaths,
    method: &str,
    path: &str,
    encoded: &str,
    value: T,
) -> PyResult<()> {
    let converted = convert_path(encoded);
    let Err(error) = tree.insert(&converted, value) else {
        paths.insert(converted, path.to_string());
        return Ok(());
    };
    let problem = match error {
        InsertError::Conflict { with } => match paths.get(&with) {
            Some(earlier) if earlier == path => return Err(already_registered(method, path)),
            Some(earlier) => format!("conflicts with {method} {earlier}. {CONFLICT_FIX}"),
            None => format!("conflicts with the route {with}. {CONFLICT_FIX}"),
        },
        InsertError::InvalidCatchAll => {
            "has a {name:path} parameter before the end of the path. Move it to the end.".into()
        }
        InsertError::InvalidParamSegment => {
            "has two parameters in one segment. Use one parameter for each segment.".into()
        }
        InsertError::InvalidParam => "has a parameter with no name, or a brace with no pair. \
                                      Write each parameter as {name} or {name:type}."
            .into(),
        other => format!("is not valid: {other}"),
    };
    Err(route_error(method, path, &problem))
}

pub struct Router {
    get: MethodRouter,
    post: MethodRouter,
    put: MethodRouter,
    patch: MethodRouter,
    delete: MethodRouter,
    head: MethodRouter,
    options: MethodRouter,
    query: MethodRouter,
    /// The handler id of each route, in the order of registration.
    handler_ids: Vec<usize>,
    /// The route of a request that matches no route. Its metadata holds the
    /// access-log filter of the API. When its plan runs Python middleware,
    /// the 404 or the 405 goes through the middleware of the API.
    no_route: Option<Route>,
}

impl Default for Router {
    fn default() -> Self {
        Self::new()
    }
}

impl Router {
    pub fn new() -> Self {
        Router {
            get: MethodRouter::new(),
            post: MethodRouter::new(),
            put: MethodRouter::new(),
            patch: MethodRouter::new(),
            delete: MethodRouter::new(),
            head: MethodRouter::new(),
            options: MethodRouter::new(),
            query: MethodRouter::new(),
            handler_ids: Vec::new(),
            no_route: None,
        }
    }

    /// Set the route of a request that matches no route. The router does not
    /// match it for a method or a path.
    pub fn set_no_route(
        &mut self,
        handler_id: usize,
        handler: Py<PyAny>,
        dispatch: Py<PyAny>,
        dispatch_sync: Py<PyAny>,
    ) {
        self.no_route = Some(Route {
            handler,
            dispatch,
            dispatch_sync,
            handler_id,
            native: None,
        });
    }

    /// The route of a request that matches no route, if the app has one.
    #[inline]
    pub fn no_route(&self) -> Option<&Route> {
        self.no_route.as_ref()
    }

    /// The handler id of each route. A native route has `NATIVE_HANDLER_ID`.
    pub fn handler_ids(&self) -> &[usize] {
        &self.handler_ids
    }

    pub fn register(
        &mut self,
        method: &str,
        path: &str,
        handler_id: usize,
        handler: Py<PyAny>,
        dispatch: Py<PyAny>,
        dispatch_sync: Py<PyAny>,
    ) -> PyResult<()> {
        let route = Route {
            handler,
            dispatch,
            dispatch_sync,
            handler_id,
            native: None,
        };
        self.insert(method, path, route)
    }

    /// Register a native route.
    pub fn register_native(
        &mut self,
        py: Python<'_>,
        method: &str,
        path: &str,
        capsule: Py<PyAny>,
        native: NativeHandler,
    ) -> PyResult<()> {
        let route = Route {
            handler: capsule,
            dispatch: py.None(),
            dispatch_sync: py.None(),
            handler_id: NATIVE_HANDLER_ID,
            native: Some(native),
        };
        self.insert(method, path, route)
    }

    /// Add a route. A route that has the method and path of another route is an
    /// error: the second handler would replace the first with no sign.
    fn insert(&mut self, method: &str, path: &str, route: Route) -> PyResult<()> {
        let method_router = match method {
            "GET" => &mut self.get,
            "POST" => &mut self.post,
            "PUT" => &mut self.put,
            "PATCH" => &mut self.patch,
            "DELETE" => &mut self.delete,
            "HEAD" => &mut self.head,
            "OPTIONS" => &mut self.options,
            "QUERY" => &mut self.query,
            _ => {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "Unsupported method: {}",
                    method
                )));
            }
        };

        let handler_id = route.handler_id;
        // The lookup gets the request path in the form of `normalize_request_path`.
        let encoded = &*encode_route_path(path);

        // Elysia-style optimization: Separate static routes from dynamic routes
        // Static routes use O(1) HashMap lookup, dynamic routes use radix tree
        if is_static_path(encoded) {
            // Static route: store in HashMap for O(1) lookup
            if method_router.static_routes.contains_key(encoded) {
                return Err(already_registered(method, path));
            }
            method_router
                .static_routes
                .insert(encoded.to_string(), route);
        } else {
            insert_dynamic(
                &mut method_router.dynamic_router,
                &mut method_router.dynamic_paths,
                method,
                path,
                encoded,
                route,
            )?;
        }
        self.handler_ids.push(handler_id);

        Ok(())
    }

    /// Find a route handler for the given method and path.
    ///
    /// Uses Elysia-style two-phase lookup:
    /// 1. O(1) HashMap lookup for static routes (no path params)
    /// 2. Radix tree lookup for dynamic routes (with path params)
    ///
    /// Returns RouteMatch enum that distinguishes between static and dynamic routes,
    /// allowing the handler to skip path param processing for static routes.
    ///
    /// This optimization significantly improves performance for APIs
    /// where most routes are static (e.g., /users, /health, /api/items).
    ///
    /// `path` is the request path in the form of `normalize_request_path`.
    ///
    /// OPTIMIZATION: #[inline] on hot path - called on every request
    #[inline]
    pub fn find<'p>(&self, method: &str, path: &'p str) -> Option<RouteMatch<'_, 'p>> {
        let method_router = match method {
            "GET" => &self.get,
            "POST" => &self.post,
            "PUT" => &self.put,
            "PATCH" => &self.patch,
            "DELETE" => &self.delete,
            "HEAD" => &self.head,
            "OPTIONS" => &self.options,
            "QUERY" => &self.query,
            _ => return None,
        };

        // Phase 1: O(1) HashMap lookup for static routes
        // This is the fast path - most API routes are static
        if let Some(route) = method_router.static_routes.get(path) {
            // Static routes have no path parameters - no HashMap allocation needed
            return Some(RouteMatch::Static(route));
        }

        // Phase 2: Radix tree lookup for dynamic routes
        // Only reached for paths with parameters like /users/{id}
        match method_router.dynamic_router.at(path) {
            Ok(Match { value, params }) => Some(RouteMatch::Dynamic(value, params)),
            Err(_) => None,
        }
    }

    /// The methods of the server, for `OPTIONS *` (RFC 9110 section 9.3.7):
    /// each method with a route on some path, and `OPTIONS`, which Bolt answers
    /// for each route path.
    pub fn server_methods(&self) -> Vec<&'static str> {
        let mut methods: Vec<&'static str> = [
            ("GET", &self.get),
            ("POST", &self.post),
            ("PUT", &self.put),
            ("PATCH", &self.patch),
            ("DELETE", &self.delete),
            ("HEAD", &self.head),
            ("OPTIONS", &self.options),
            ("QUERY", &self.query),
        ]
        .into_iter()
        .filter(|(_, method_router)| method_router.has_routes())
        .map(|(method, _)| method)
        .collect();
        // The same order as `find_all_methods`: an automatic OPTIONS comes last.
        if !methods.contains(&"OPTIONS") {
            methods.push("OPTIONS");
        }
        methods
    }

    /// Find all HTTP methods that have handlers registered for the given path.
    /// Used for automatic OPTIONS handling to return the Allow header.
    ///
    /// Returns a vector of method names (e.g., ["GET", "POST", "PUT"]).
    /// Always includes "OPTIONS" if any methods are found (for automatic OPTIONS support).
    pub fn find_all_methods(&self, path: &str) -> Vec<String> {
        let mut methods = Vec::new();

        // Check each method router to see if it has a handler for this path
        // Need to check both static routes (HashMap) and dynamic routes (radix tree)
        let method_routers = [
            ("GET", &self.get),
            ("POST", &self.post),
            ("PUT", &self.put),
            ("PATCH", &self.patch),
            ("DELETE", &self.delete),
            ("HEAD", &self.head),
            ("OPTIONS", &self.options),
            ("QUERY", &self.query),
        ];

        for (method_name, method_router) in method_routers.iter() {
            // Check static routes first (O(1)), then dynamic routes (radix tree).
            if method_router.static_routes.contains_key(path)
                || method_router.dynamic_router.at(path).is_ok()
            {
                methods.push(method_name.to_string());
            }
        }

        // If we found any methods and OPTIONS is not explicitly registered, add it
        // (automatic OPTIONS support for all routes)
        if !methods.is_empty() && !methods.contains(&"OPTIONS".to_string()) {
            methods.push("OPTIONS".to_string());
        }

        methods
    }
}

/// URL-decode a path param (`hello%20world` yields `hello world`).
/// A value that does not decode to UTF-8 stays as it is.
/// A `+` in a path is a literal `+`, so only a `%` starts a decode.
#[inline]
pub fn decode_path_param(value: &str) -> Cow<'_, str> {
    if memchr::memchr(b'%', value.as_bytes()).is_some()
        && let Ok(decoded) = urlencoding::decode(value)
    {
        return decoded;
    }
    Cow::Borrowed(value)
}

/// URL-decode path parameters in place, as `decode_path_param` does.
#[inline]
pub fn decode_path_params(params: &mut AHashMap<String, String>) {
    for v in params.values_mut() {
        if let Cow::Owned(s) = decode_path_param(v) {
            *v = s;
        }
    }
}

/// Query keys and values, decoded as Django `QueryDict` decodes them.
/// A key or a value borrows from the query string when it needs no decode.
pub type QueryParams<'a> = AHashMap<Cow<'a, str>, Cow<'a, str>>;

/// Each sequence query key of a route, with its values in the order of the query.
pub type QuerySequences<'a> = Vec<(Cow<'a, str>, Vec<Cow<'a, str>>)>;

/// Decode one query key or value, as Django `QueryDict` does (`application/x-www-form-urlencoded`).
/// A `+` becomes a space and `%XX` becomes a byte, so `%2B` gives a literal `+`.
/// Bytes that are not UTF-8 become U+FFFD, as in Python `unquote`.
/// Do not use this for path params: a `+` in a path is a literal `+`.
#[inline]
pub fn decode_query_component(value: &str) -> Cow<'_, str> {
    // Keys and values are short. An inline scan costs less than a `memchr` call.
    if value.bytes().any(|byte| byte == b'%' || byte == b'+') {
        decode_escaped_query_component(value)
    } else {
        Cow::Borrowed(value)
    }
}

/// Decode a component that has a `%` or a `+`, in one pass.
/// It is out of line, so that the check in `decode_query_component` inlines.
#[inline(never)]
fn decode_escaped_query_component(value: &str) -> Cow<'_, str> {
    let bytes = value.as_bytes();
    if !bytes.contains(&b'%') {
        return Cow::Owned(value.replace('+', " "));
    }
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                decoded.push(b' ');
                i += 1;
            }
            b'%' => match (hex_digit(bytes.get(i + 1)), hex_digit(bytes.get(i + 2))) {
                (Some(high), Some(low)) => {
                    decoded.push((high << 4) | low);
                    i += 3;
                }
                // Not an escape: the `%` stays, as in Python `unquote`.
                _ => {
                    decoded.push(b'%');
                    i += 1;
                }
            },
            byte => {
                decoded.push(byte);
                i += 1;
            }
        }
    }
    match String::from_utf8(decoded) {
        Ok(text) => Cow::Owned(text),
        Err(error) => Cow::Owned(String::from_utf8_lossy(error.as_bytes()).into_owned()),
    }
}

#[inline]
fn hex_digit(byte: Option<&u8>) -> Option<u8> {
    match *byte? {
        digit @ b'0'..=b'9' => Some(digit - b'0'),
        letter @ b'a'..=b'f' => Some(letter - b'a' + 10),
        letter @ b'A'..=b'F' => Some(letter - b'A' + 10),
        _ => None,
    }
}

/// The number of bytes of a raw key or value after its percent-decoding.
///
/// `DJANGO_BOLT_MAX_PARAM_LENGTH` counts these bytes. The decoded text can be
/// longer, because U+FFFD has three bytes and a Latin-1 character has two.
pub fn percent_decoded_len(raw: &[u8]) -> usize {
    let mut escapes = 0;
    let mut start = 0;
    while let Some(offset) = memchr::memchr(b'%', &raw[start..]) {
        let at = start + offset;
        if hex_digit(raw.get(at + 1)).is_some() && hex_digit(raw.get(at + 2)).is_some() {
            escapes += 1;
            start = at + 3;
        } else {
            start = at + 1;
        }
    }
    raw.len() - 2 * escapes
}

/// Decode one key or value of a form body that is not UTF-8, as Django does.
///
/// Django `QueryDict` reads such a body as Latin-1, as a whole. Thus a byte
/// that is not ASCII gives the character with the same code. Each run of ASCII
/// bytes decodes as in `decode_query_component`, as Python `unquote_plus` does.
pub fn decode_latin1_query_component(raw: &[u8]) -> String {
    let mut text = String::with_capacity(raw.len() * 2);
    let mut run = Vec::new();
    let mut i = 0;
    while i < raw.len() {
        match raw[i] {
            b'+' => run.push(b' '),
            b'%' => match (hex_digit(raw.get(i + 1)), hex_digit(raw.get(i + 2))) {
                (Some(high), Some(low)) => {
                    run.push((high << 4) | low);
                    i += 2;
                }
                _ => run.push(b'%'),
            },
            byte if byte.is_ascii() => run.push(byte),
            byte => {
                text.push_str(&String::from_utf8_lossy(&run));
                run.clear();
                text.push(char::from(byte));
            }
        }
        i += 1;
    }
    text.push_str(&String::from_utf8_lossy(&run));
    text
}

/// Split a query string into raw (key, value) pairs, in their order.
/// The rules are those of Python `parse_qsl` for Django `QueryDict`, and of the
/// WHATWG `application/x-www-form-urlencoded` parser. An empty pair is skipped.
/// A pair with no `=` has an empty value. An empty key stays.
#[inline]
pub fn raw_query_pairs(query: &str) -> impl Iterator<Item = (&str, &str)> {
    query
        .split('&')
        .filter(|pair| !pair.is_empty())
        .map(|pair| pair.split_once('=').unwrap_or((pair, "")))
}

/// Split a query string into decoded (key, value) pairs, in their order.
/// See `raw_query_pairs` for the rules.
#[inline]
pub fn query_pairs(query: &str) -> impl Iterator<Item = (Cow<'_, str>, Cow<'_, str>)> {
    raw_query_pairs(query)
        .map(|(key, value)| (decode_query_component(key), decode_query_component(value)))
}

/// The byte counts that the client sent for the values of a raw query.
///
/// `DJANGO_BOLT_MAX_PARAM_LENGTH` counts the bytes of a query value after its
/// percent-decoding. The decoded text is never shorter, so a check needs these
/// counts only for a text over the limit. The first such check reads the whole
/// query in one pass. Each later check uses the result of that pass.
pub struct QuerySentLens<'q> {
    query: &'q str,
    max_length: usize,
    lens: Option<AHashMap<Cow<'q, str>, SentLens>>,
}

/// The byte counts of the values of one query key.
#[derive(Clone, Copy)]
struct SentLens {
    /// The count of the last value, which the query map keeps.
    last: usize,
    /// The count of the first value over the limit.
    first_over: Option<usize>,
}

impl<'q> QuerySentLens<'q> {
    /// Hold `query` for the checks against `max_length`. This does not read it.
    #[inline]
    pub const fn new(query: &'q str, max_length: usize) -> Self {
        Self {
            query,
            max_length,
            lens: None,
        }
    }

    #[inline]
    pub const fn query(&self) -> &'q str {
        self.query
    }

    #[inline]
    pub const fn max_length(&self) -> usize {
        self.max_length
    }

    /// The byte count of the last value of `name`.
    pub fn last(&mut self, name: &str) -> Option<usize> {
        self.lens_of(name).map(|lens| lens.last)
    }

    /// The byte count of the first value of `name` that is over the limit.
    pub fn first_over(&mut self, name: &str) -> Option<usize> {
        self.lens_of(name).and_then(|lens| lens.first_over)
    }

    #[cold]
    fn lens_of(&mut self, name: &str) -> Option<SentLens> {
        let (query, max_length) = (self.query, self.max_length);
        self.lens
            .get_or_insert_with(|| read_sent_lens(query, max_length))
            .get(name)
            .copied()
    }
}

#[cold]
fn read_sent_lens(query: &str, max_length: usize) -> AHashMap<Cow<'_, str>, SentLens> {
    #[cfg(test)]
    QUERY_SCANS.with(|scans| scans.set(scans.get() + 1));
    let mut lens: AHashMap<Cow<'_, str>, SentLens> = AHashMap::new();
    for (key, value) in raw_query_pairs(query) {
        let len = percent_decoded_len(value.as_bytes());
        let over = (len > max_length).then_some(len);
        lens.entry(decode_query_component(key))
            .and_modify(|lens| {
                lens.last = len;
                lens.first_over = lens.first_over.or(over);
            })
            .or_insert(SentLens {
                last: len,
                first_over: over,
            });
    }
    lens
}

#[cfg(test)]
thread_local! {
    /// The number of passes of `read_sent_lens` on this thread.
    pub(crate) static QUERY_SCANS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// Parse a query string into a map. A repeated key keeps its last value, as `QueryDict[key]` does.
#[inline]
pub fn parse_query_string(query: &str) -> QueryParams<'_> {
    if query.is_empty() {
        return QueryParams::new();
    }
    // One pair for each `&`, but at most 16. Thus a query of many `&` cannot make a large map.
    let pairs = query.bytes().filter(|&byte| byte == b'&').count() + 1;
    let mut params = QueryParams::with_capacity(pairs.min(16));
    params.extend(query_pairs(query));
    params
}

/// Collect each value of the query keys in `keys`, in the order of the query.
///
/// `parse_query_string` keeps the last value of a repeated key. A sequence
/// parameter (`list[int]`, `set[str]`) takes all of them, so the route lists
/// its sequence keys and this second pass reads only those. It splits and
/// decodes the pairs with `query_pairs`, so a value decodes as a scalar does.
/// A key that is not in the query is not in the result. A value that has no
/// escape borrows from the query, so it does not allocate.
pub fn collect_query_sequences<'a>(query: &'a str, keys: &AHashSet<String>) -> QuerySequences<'a> {
    let mut sequences: QuerySequences<'a> = Vec::new();
    for (key, value) in query_pairs(query) {
        if !keys.contains(key.as_ref()) {
            continue;
        }
        match sequences.iter_mut().find(|(name, _)| *name == key) {
            Some((_, values)) => values.push(value),
            None => sequences.push((key, vec![value])),
        }
    }
    sequences
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    fn owned(sequences: QuerySequences<'_>) -> Vec<(String, Vec<String>)> {
        sequences
            .into_iter()
            .map(|(name, values)| {
                (
                    name.into_owned(),
                    values.into_iter().map(Cow::into_owned).collect(),
                )
            })
            .collect()
    }

    #[test]
    fn convert_path_makes_a_path_param_a_catch_all() {
        assert_eq!(convert_path("/files/{rest:path}"), "/files/{*rest}");
        assert_eq!(convert_path("/admin/{path:path}"), "/admin/{*path}");
        // Another type keeps only the name.
        assert_eq!(convert_path("/items/{id:int}"), "/items/{id}");
        assert_eq!(convert_path("/items/{id}/tags"), "/items/{id}/tags");
    }

    const METHODS: [&str; 8] = [
        "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "QUERY",
    ];

    /// A router with the handler id of each route at its index. Each callable is `None`.
    fn router_with(routes: &[(&str, &str)]) -> Router {
        Python::initialize();
        Python::attach(|py| {
            let mut router = Router::new();
            for (handler_id, (method, path)) in routes.iter().enumerate() {
                router
                    .register(method, path, handler_id, py.None(), py.None(), py.None())
                    .unwrap();
            }
            router
        })
    }

    type Params = Option<Vec<(String, String)>>;

    /// The handler id of the match, and its decoded path params in name order.
    fn lookup(router: &Router, method: &str, path: &str) -> Option<(usize, Params)> {
        let found = router.find(method, path)?;
        let handler_id = found.handler_id();
        assert_eq!(found.route().handler_id, handler_id);
        let (route, params) = found.into_parts();
        assert_eq!(route.handler_id, handler_id);
        let params = params.map(|params| {
            let mut params: Vec<(String, String)> = params
                .into_iter()
                .map(|(name, value)| (name.to_string(), value.into_owned()))
                .collect();
            params.sort();
            params
        });
        Some((handler_id, params))
    }

    fn params(pairs: &[(&str, &str)]) -> Params {
        Some(
            pairs
                .iter()
                .map(|(name, value)| (name.to_string(), value.to_string()))
                .collect(),
        )
    }

    /// A Python route is unique too. The second insert is an error and the first route stays.
    #[test]
    fn a_python_route_does_not_replace_an_earlier_route_of_the_same_static_path() {
        let mut router = router_with(&[("GET", "/items")]);
        Python::attach(|py| {
            let error = router
                .register("GET", "/items", 1, py.None(), py.None(), py.None())
                .unwrap_err();
            assert_eq!(
                error.to_string(),
                "ValueError: Failed to register route: GET /items is already registered"
            );
        });
        assert_eq!(lookup(&router, "GET", "/items"), Some((0, None)));
        assert_eq!(router.handler_ids(), [0]);
    }

    #[test]
    fn each_method_finds_only_its_own_routes() {
        let routes: Vec<(&str, &str)> = METHODS
            .iter()
            .flat_map(|method| [(*method, "/items"), (*method, "/items/{id}")])
            .collect();
        let router = router_with(&routes);
        for (index, method) in METHODS.iter().enumerate() {
            assert_eq!(lookup(&router, method, "/items"), Some((2 * index, None)));
            assert_eq!(
                lookup(&router, method, "/items/7"),
                Some((2 * index + 1, params(&[("id", "7")])))
            );
        }

        let router = router_with(&[("GET", "/items"), ("GET", "/items/{id}")]);
        for method in &METHODS[1..] {
            assert_eq!(lookup(&router, method, "/items"), None);
            assert_eq!(lookup(&router, method, "/items/7"), None);
        }
    }

    #[test]
    fn an_unknown_method_does_not_register_and_finds_nothing() {
        let mut router = router_with(&[("GET", "/items")]);
        Python::attach(|py| {
            let error = router
                .register("TRACE", "/items", 1, py.None(), py.None(), py.None())
                .unwrap_err();
            assert_eq!(error.to_string(), "ValueError: Unsupported method: TRACE");
        });
        assert_eq!(lookup(&router, "TRACE", "/items"), None);
        assert_eq!(lookup(&router, "get", "/items"), None);
    }

    #[test]
    fn a_static_route_wins_and_has_no_params() {
        let router = router_with(&[("GET", "/users/{id}"), ("GET", "/users/me")]);
        assert_eq!(lookup(&router, "GET", "/users/me"), Some((1, None)));
        assert_eq!(
            lookup(&router, "GET", "/users/42"),
            Some((0, params(&[("id", "42")])))
        );
        assert_eq!(lookup(&router, "GET", "/users"), None);
        assert_eq!(lookup(&router, "GET", "/users/42/posts"), None);
    }

    #[test]
    fn a_dynamic_route_gives_each_param() {
        let router = router_with(&[
            ("GET", "/orgs/{org}/repos/{repo:str}"),
            ("GET", "/files/{rest:path}"),
        ]);
        assert_eq!(
            lookup(&router, "GET", "/orgs/acme/repos/widgets"),
            Some((0, params(&[("org", "acme"), ("repo", "widgets")])))
        );
        // A path param takes the rest of the path. Only `%XX` decodes.
        assert_eq!(
            lookup(&router, "GET", "/files/a/b%20c+d.txt"),
            Some((1, params(&[("rest", "a/b c+d.txt")])))
        );
    }

    #[test]
    fn a_path_param_borrows_from_the_path_unless_it_decodes() {
        let router = router_with(&[("GET", "/items/{id}/{name}")]);
        let (_, params) = router.find("GET", "/items/7/a%20b").unwrap().into_parts();
        let params = params.unwrap();
        assert!(matches!(params["id"], Cow::Borrowed("7")));
        assert!(matches!(&params["name"], Cow::Owned(name) if name == "a b"));
    }

    #[test]
    fn encode_route_path_escapes_what_a_url_path_cannot_hold() {
        assert!(matches!(
            encode_route_path("/items/{id}/a-b_c.d~e:f@g"),
            Cow::Borrowed(_)
        ));
        assert_eq!(encode_route_path("/a b"), "/a%20b");
        assert_eq!(encode_route_path("/\u{fc}"), "/%C3%BC");
        assert_eq!(encode_route_path("/\u{20ac}/x?y#z"), "/%E2%82%AC/x%3Fy%23z");
        // A parameter keeps its name, and an escape stays as it is.
        assert_eq!(
            encode_route_path("/\u{fc}/{n\u{e4}me}/{rest:path}"),
            "/%C3%BC/{n\u{e4}me}/{rest:path}"
        );
        assert_eq!(encode_route_path("/%C3%BC b"), "/%C3%BC%20b");
    }

    #[test]
    fn a_route_path_matches_the_escaped_request_path() {
        let router = router_with(&[("GET", "/\u{fc} b"), ("GET", "/\u{fc} b/{id}")]);
        assert_eq!(lookup(&router, "GET", "/%C3%BC%20b"), Some((0, None)));
        assert_eq!(
            lookup(&router, "GET", "/%C3%BC%20b/a%20b"),
            Some((1, params(&[("id", "a b")])))
        );
        assert_eq!(lookup(&router, "GET", "/\u{fc} b"), None);
    }

    #[test]
    fn normalize_request_path_gives_one_form_to_each_escape() {
        // No `%`, or each escape in its form: the path stays borrowed.
        for path in ["/", "/items/3", "/a+b:c", "/a%20b/%C3%BC/x%2Fy%2541"] {
            assert!(
                matches!(normalize_request_path(path), Cow::Borrowed(same) if same == path),
                "{path}"
            );
        }
        // The letter case of the digits.
        assert_eq!(normalize_request_path("/%c3%bC/a%2fb"), "/%C3%BC/a%2Fb");
        // An escape of a character that a path holds with no escape.
        assert_eq!(normalize_request_path("/%61%2D%7e/%3a%40%2B"), "/a-~/:@+");
        // `%2F` and `%25` stay, so a segment and a later decode do not change.
        assert_eq!(normalize_request_path("/a%2Fb%2f%2541"), "/a%2Fb%2F%2541");
        // A `%` that starts no escape is a literal `%`. It does not make an escape.
        assert_eq!(normalize_request_path("/100%"), "/100%25");
        assert_eq!(normalize_request_path("/%zz%4"), "/%25zz%254");
        assert_eq!(normalize_request_path("/%%341"), "/%2541");
        assert_eq!(normalize_request_path("/%\u{fc}"), "/%25\u{fc}");
    }

    #[test]
    fn a_request_path_matches_for_each_form_of_an_escape() {
        let router = router_with(&[
            ("GET", "/\u{fc}"),
            ("GET", "/a"),
            ("GET", "/%c3%a9/%62"),
            ("GET", "/a:b/{id}"),
            ("GET", "/100%"),
        ]);
        let find = |path: &str| lookup(&router, "GET", &normalize_request_path(path));
        assert_eq!(find("/%c3%bc"), Some((0, None)));
        assert_eq!(find("/%C3%BC"), Some((0, None)));
        assert_eq!(find("/%61"), Some((1, None)));
        assert_eq!(find("/%C3%A9/b"), Some((2, None)));
        assert_eq!(
            find("/a%3ab/x%2fy%2541"),
            Some((3, params(&[("id", "x/y%41")])))
        );
        assert_eq!(find("/100%25"), Some((4, None)));
        assert_eq!(find("/100%"), Some((4, None)));
        // An escaped `/` is data of one segment.
        assert_eq!(find("/a:b%2Fx"), None);
    }

    proptest! {
        /// The result has one form, and the bytes of the path do not change.
        #[test]
        fn normalize_request_path_keeps_the_decoded_path(
            path in "(/|%|%[0-9a-fA-F]{2}|[a-zA-Z0-9._~:@+ -]|\\PC){0,24}",
        ) {
            let normalized = normalize_request_path(&path);
            prop_assert_eq!(
                urlencoding::decode_binary(normalized.as_bytes()),
                urlencoding::decode_binary(path.as_bytes())
            );
            // A second call changes nothing and does not allocate.
            prop_assert!(matches!(normalize_request_path(&normalized), Cow::Borrowed(_)));
            // The `/` between segments does not change, and no escape gives one.
            prop_assert_eq!(normalized.matches('/').count(), path.matches('/').count());
            // A route path and a request path get the same form.
            if !path.contains(['{', '}']) {
                let route = encode_route_path(&path);
                prop_assert_eq!(normalize_request_path(&route), route.as_ref());
                prop_assert_eq!(
                    urlencoding::decode_binary(route.as_bytes()),
                    urlencoding::decode_binary(path.as_bytes())
                );
            }
            if !path.contains('%') {
                prop_assert!(matches!(normalized, Cow::Borrowed(_)));
            }
        }
    }

    #[test]
    fn a_path_param_decodes_once() {
        let router = router_with(&[("GET", "/items/{id}")]);
        let (_, params) = router.find("GET", "/items/a%252Fb").unwrap().into_parts();
        assert_eq!(params.unwrap()["id"], "a%2Fb");
    }

    #[test]
    fn a_route_that_conflicts_does_not_register() {
        let mut router = router_with(&[("GET", "/items/{id}")]);
        Python::attach(|py| {
            router
                .register("GET", "/items/{key}", 1, py.None(), py.None(), py.None())
                .unwrap_err();
        });
        assert_eq!(
            lookup(&router, "GET", "/items/1"),
            Some((0, params(&[("id", "1")])))
        );
        assert_eq!(router.handler_ids(), [0]);
    }

    /// The error that registering `method path` after the `earlier` routes gives.
    fn register_error(earlier: &[(&str, &str)], method: &str, path: &str) -> String {
        let mut router = router_with(earlier);
        Python::attach(|py| {
            router
                .register(method, path, earlier.len(), py.None(), py.None(), py.None())
                .unwrap_err()
                .to_string()
        })
    }

    #[test]
    fn a_dynamic_route_at_a_registered_path_is_already_registered() {
        for path in ["/items/{id}", "/files/{rest:path}", "/\u{fc} b/{id}"] {
            assert_eq!(
                register_error(&[("GET", path)], "GET", path),
                format!("ValueError: Failed to register route: GET {path} is already registered")
            );
        }
        assert_eq!(
            register_error(&[("GET", "/\u{fc} b")], "GET", "/\u{fc} b"),
            "ValueError: Failed to register route: GET /\u{fc} b is already registered"
        );
    }

    #[test]
    fn a_conflict_names_both_routes_as_they_were_written() {
        let fix =
            "Keep one of the two routes, or add a fixed segment before the parameter in one path.";
        for (earlier, path) in [
            ("/files/{file_id}", "/files/{file_path:path}"),
            ("/files/{file_path:path}", "/files/{file_id}"),
            ("/{p:path}", "/{a}/{b}"),
            ("/articles/{slug}", "/articles/{article_id}"),
            ("/items/{id:int}", "/items/{id:str}"),
            ("/files/{a:path}", "/files/{b:path}"),
            ("/\u{fc} b/{id}", "/\u{fc} b/{rest:path}"),
        ] {
            assert_eq!(
                register_error(&[("PUT", earlier)], "PUT", path),
                format!(
                    "ValueError: Failed to register route: PUT {path} conflicts with PUT {earlier}. {fix}"
                )
            );
        }
        // The new route conflicts with a node that several routes share.
        assert_eq!(
            register_error(&[("GET", "/{a}/x"), ("GET", "/{a}/y")], "GET", "/{p:path}"),
            format!(
                "ValueError: Failed to register route: GET /{{p:path}} conflicts with GET /{{a}}/x. {fix}"
            )
        );
    }

    #[test]
    fn a_malformed_path_error_names_the_route() {
        let param = "has a parameter with no name, or a brace with no pair. \
                     Write each parameter as {name} or {name:type}.";
        for (path, problem) in [
            (
                "/files/{p:path}/meta",
                "has a {name:path} parameter before the end of the path. Move it to the end.",
            ),
            (
                "/files/{a}-{b}",
                "has two parameters in one segment. Use one parameter for each segment.",
            ),
            ("/e/{}", param),
            ("/e/{:int}", param),
            ("/e/{id", param),
            ("/e/{id/x", param),
            ("/e/{id}}", param),
        ] {
            assert_eq!(
                register_error(&[], "POST", path),
                format!("ValueError: Failed to register route: POST {path} {problem}")
            );
        }
    }

    #[test]
    fn a_second_static_route_does_not_replace_the_first() {
        let mut router = router_with(&[("GET", "/items"), ("POST", "/items")]);
        Python::attach(|py| {
            let error = router
                .register("GET", "/items", 2, py.None(), py.None(), py.None())
                .unwrap_err()
                .to_string();
            assert_eq!(
                error,
                "ValueError: Failed to register route: GET /items is already registered"
            );
        });
        assert_eq!(lookup(&router, "GET", "/items"), Some((0, None)));
        assert_eq!(lookup(&router, "POST", "/items"), Some((1, None)));
    }

    #[test]
    fn find_all_methods_lists_the_methods_of_a_path_and_options() {
        let router = router_with(&[
            ("GET", "/items"),
            ("POST", "/items"),
            ("PUT", "/items"),
            ("PATCH", "/items"),
            ("HEAD", "/items"),
            ("QUERY", "/items"),
            ("DELETE", "/items/{id}"),
            ("GET", "/cors"),
            ("OPTIONS", "/cors"),
        ]);
        assert_eq!(
            router.find_all_methods("/items"),
            ["GET", "POST", "PUT", "PATCH", "HEAD", "QUERY", "OPTIONS"]
        );
        assert_eq!(router.find_all_methods("/items/3"), ["DELETE", "OPTIONS"]);
        // A registered OPTIONS route is listed once.
        assert_eq!(router.find_all_methods("/cors"), ["GET", "OPTIONS"]);
        assert!(router.find_all_methods("/none").is_empty());
    }

    #[test]
    fn server_methods_lists_each_method_with_a_route_and_options() {
        let router = router_with(&[
            ("GET", "/items"),
            ("DELETE", "/items/{id}"),
            ("QUERY", "/q"),
        ]);
        assert_eq!(
            router.server_methods(),
            ["GET", "DELETE", "QUERY", "OPTIONS"]
        );
        // A registered OPTIONS route keeps its place and is listed once.
        let router = router_with(&[("POST", "/a"), ("OPTIONS", "/a"), ("QUERY", "/a")]);
        assert_eq!(router.server_methods(), ["POST", "OPTIONS", "QUERY"]);
        // With no route, Bolt still answers OPTIONS.
        assert_eq!(Router::new().server_methods(), ["OPTIONS"]);
    }

    #[test]
    fn a_routable_method_is_one_of_the_methods_of_the_router() {
        for method in [
            "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "QUERY",
        ] {
            assert!(is_routable_method(method), "{method}");
        }
        for method in ["get", "Get", "TRACE", "CONNECT", "PROPFIND", "FOO", ""] {
            assert!(!is_routable_method(method), "{method}");
        }
    }

    #[test]
    fn collect_query_sequences_keeps_each_value_of_a_listed_key_in_order() {
        let keys: AHashSet<String> = ["tag".to_string(), "id".to_string()].into_iter().collect();
        let sequences = owned(collect_query_sequences(
            "tag=b&page=2&tag=a%20c&id=1&tag=b&empty",
            &keys,
        ));
        assert_eq!(
            sequences,
            vec![
                (
                    "tag".to_string(),
                    vec!["b".to_string(), "a c".to_string(), "b".to_string()]
                ),
                ("id".to_string(), vec!["1".to_string()]),
            ]
        );
    }

    #[test]
    fn collect_query_sequences_reads_a_key_with_no_value_as_empty() {
        let keys: AHashSet<String> = ["tag".to_string()].into_iter().collect();
        assert_eq!(
            owned(collect_query_sequences("tag&tag=", &keys)),
            vec![("tag".to_string(), vec![String::new(), String::new()])]
        );
        assert!(collect_query_sequences("other=1", &keys).is_empty());
    }

    #[test]
    fn collect_query_sequences_decodes_plus_as_a_space_as_the_scalar_parser_does() {
        let keys: AHashSet<String> = ["tag".to_string()].into_iter().collect();
        assert_eq!(
            owned(collect_query_sequences("tag=a+b&t%61g=c%2Bd", &keys)),
            vec![(
                "tag".to_string(),
                vec!["a b".to_string(), "c+d".to_string()]
            )]
        );
    }

    #[test]
    fn test_decode_path_params() {
        let mut params = AHashMap::new();
        params.insert("space".to_string(), "hello%20world".to_string());
        params.insert("slash".to_string(), "a%2Fb".to_string());
        params.insert("newline".to_string(), "%0A".to_string());
        params.insert("plain".to_string(), "abc".to_string());
        params.insert("plus".to_string(), "a+b".to_string());
        // Not valid UTF-8 after decoding: the value stays as it is.
        params.insert("bad".to_string(), "%FF".to_string());

        decode_path_params(&mut params);

        assert_eq!(params["space"], "hello world");
        assert_eq!(params["slash"], "a/b");
        assert_eq!(params["newline"], "\n");
        assert_eq!(params["plain"], "abc");
        assert_eq!(params["plus"], "a+b");
        assert_eq!(params["bad"], "%FF");
    }

    #[test]
    fn test_parse_query_string_decodes_plus_as_space() {
        let params =
            parse_query_string("q=hello+world&tag=a%2Bb&mixed=a+b%20c&my+key=1&flag+on&plain=x");

        assert_eq!(params["q"], "hello world");
        assert_eq!(params["tag"], "a+b");
        assert_eq!(params["mixed"], "a b c");
        assert_eq!(params["my key"], "1");
        assert_eq!(params["flag on"], "");
        assert_eq!(params["plain"], "x");
    }

    #[test]
    fn test_parse_query_string_replaces_bytes_that_are_not_utf8() {
        // Django `QueryDict` decodes with errors="replace".
        let params = parse_query_string("bad=a+%FF&cut=%E2%82&ok=%C3%A9&%FF=key");

        assert_eq!(params["bad"], "a \u{FFFD}");
        assert_eq!(params["cut"], "\u{FFFD}");
        assert_eq!(params["ok"], "é");
        assert_eq!(params["\u{FFFD}"], "key");
    }

    #[test]
    fn test_parse_query_string_keeps_empty_keys_and_skips_empty_pairs() {
        let params = parse_query_string("=v&&flag&a=1&a=2&%zz=%&");

        assert_eq!(params[""], "v");
        assert_eq!(params["flag"], "");
        assert_eq!(params["a"], "2");
        assert_eq!(params["%zz"], "%");
        assert_eq!(params.len(), 4);
    }

    #[test]
    fn test_parse_query_string_borrows_what_needs_no_decode() {
        let params = parse_query_string("page=2&q=a+b");

        let (key, value) = params.get_key_value("page").unwrap();
        assert!(matches!(key, Cow::Borrowed(_)));
        assert!(matches!(value, Cow::Borrowed(_)));
        assert!(matches!(params["q"], Cow::Owned(_)));
    }

    #[test]
    fn test_query_pairs_keep_their_order() {
        let pairs: Vec<(String, String)> = query_pairs("b=2&a=1&flag&b=3")
            .map(|(key, value)| (key.into_owned(), value.into_owned()))
            .collect();

        let expected = [("b", "2"), ("a", "1"), ("flag", ""), ("b", "3")];
        assert_eq!(pairs, expected.map(|(k, v)| (k.to_string(), v.to_string())));
    }

    /// Pieces of a raw query: separators, valid and broken escapes, and
    /// escapes of UTF-8 bytes, valid and not.
    const QUERY_PIECES: &[&str] = &[
        "a",
        "Z",
        "0",
        "é",
        "+",
        "%",
        "%2",
        "%2B",
        "%20",
        "%3D",
        "%26",
        "%C3%A9",
        "%FF",
        "%E2%82",
        "%ED%A0%80",
        "%zz",
        "=",
        "&",
        "&&",
    ];

    fn raw_query() -> impl Strategy<Value = String> {
        prop::collection::vec(prop::sample::select(QUERY_PIECES), 0..16)
            .prop_map(|pieces| pieces.concat())
    }

    /// Bytes of a raw component: escapes, valid and not, and any byte.
    fn raw_bytes() -> impl Strategy<Value = Vec<u8>> {
        let piece = prop_oneof![
            prop::sample::select(QUERY_PIECES).prop_map(|piece| piece.as_bytes().to_vec()),
            any::<u8>().prop_map(|byte| vec![byte]),
            Just(b"%C3".to_vec()),
        ];
        prop::collection::vec(piece, 0..16).prop_map(|pieces| pieces.concat())
    }

    /// What Django gives for one component of a body that is not UTF-8.
    ///
    /// `QueryDict` decodes the body as Latin-1. Python `unquote_plus` then
    /// changes `+` to a space, and unquotes each run of ASCII characters to
    /// bytes, which decode as UTF-8 with U+FFFD for a bad sequence.
    fn django_latin1_component(raw: &[u8]) -> String {
        let text: String = raw.iter().map(|&byte| char::from(byte)).collect();
        let text = text.replace('+', " ");
        let unquote = |run: &str| {
            String::from_utf8_lossy(&urlencoding::decode_binary(run.as_bytes())).into_owned()
        };
        let mut decoded = String::new();
        let mut run = String::new();
        for character in text.chars() {
            if character.is_ascii() {
                run.push(character);
            } else {
                decoded.push_str(&unquote(&run));
                run.clear();
                decoded.push(character);
            }
        }
        decoded.push_str(&unquote(&run));
        decoded
    }

    /// The decoded byte count of each value of `name`, in order: one pass for each name.
    fn query_value_lens<'q>(query: &'q str, name: &'q str) -> impl Iterator<Item = usize> + 'q {
        raw_query_pairs(query)
            .filter(move |(key, _)| decode_query_component(key) == name)
            .map(|(_, value)| percent_decoded_len(value.as_bytes()))
    }

    #[test]
    fn query_sent_lens_counts_each_value_of_a_name_after_its_decode() {
        let query = "v=%FF%FF&w=abc&v=a+b%FF&%76=%C3%A9";
        assert_eq!(query_value_lens(query, "v").collect::<Vec<_>>(), [2, 4, 2]);
        let mut lens = QuerySentLens::new(query, 2);
        assert_eq!(lens.last("v"), Some(2));
        assert_eq!(lens.first_over("v"), Some(4));
        assert_eq!(lens.last("w"), Some(3));
        assert_eq!(lens.last("x"), None);
        assert_eq!(lens.first_over("x"), None);
    }

    #[test]
    fn query_sent_lens_reads_the_query_once_and_only_when_asked() {
        let scans = || QUERY_SCANS.with(std::cell::Cell::get);
        let before = scans();
        let mut lens = QuerySentLens::new("a=1&b=%FF&a=%FF%FF", 1);
        assert_eq!(scans(), before);
        for name in ["a", "b", "c", "a"] {
            lens.last(name);
            lens.first_over(name);
        }
        assert_eq!(scans(), before + 1);
    }

    /// Encode a form component, with `+` or `%20` for a space.
    fn form_encode(text: &str, plus_for_space: bool) -> String {
        let encoded = urlencoding::encode(text).into_owned();
        if plus_for_space {
            encoded.replace("%20", "+")
        } else {
            encoded
        }
    }

    proptest! {
        // A raw query is cheap to check. The hand-written test that these
        // replace ran 20,000 queries, so each run checks at least that many.
        #![proptest_config(ProptestConfig {
            cases: ProptestConfig::default().cases.max(20_000),
            ..ProptestConfig::default()
        })]

        /// The parser gives the pairs of the WHATWG `application/x-www-form-urlencoded`
        /// parser (in `serde_urlencoded`), which gives what Django `QueryDict` gives.
        #[test]
        fn parse_query_string_matches_the_whatwg_parser(query in raw_query()) {
            let expected: AHashMap<String, String> =
                serde_urlencoded::from_str::<Vec<(String, String)>>(&query)
                    .unwrap()
                    .into_iter()
                    .collect();
            let actual: AHashMap<String, String> = parse_query_string(&query)
                .into_iter()
                .map(|(key, value)| (key.into_owned(), value.into_owned()))
                .collect();
            prop_assert_eq!(actual, expected);
        }

        /// A sequence key gets each of its values, in order; the map gets the last one.
        #[test]
        fn sequences_and_the_map_agree_with_the_pairs(query in raw_query()) {
            let map = parse_query_string(&query);
            let pairs: Vec<(String, String)> = query_pairs(&query)
                .map(|(key, value)| (key.into_owned(), value.into_owned()))
                .collect();
            let keys: AHashSet<String> = pairs.iter().map(|(key, _)| key.clone()).collect();
            for (key, values) in owned(collect_query_sequences(&query, &keys)) {
                let expected: Vec<String> = pairs
                    .iter()
                    .filter(|(name, _)| *name == key)
                    .map(|(_, value)| value.clone())
                    .collect();
                let last = map.get(key.as_str()).map(|value| value.to_string());
                prop_assert_eq!(values.last(), last.as_ref());
                prop_assert_eq!(values, expected);
            }
        }
    }

    proptest! {
        #[test]
        fn an_encoded_component_decodes_to_its_text(text in any::<String>(), plus in any::<bool>()) {
            let encoded = form_encode(&text, plus);
            prop_assert_eq!(decode_query_component(&encoded), text.as_str());
        }

        #[test]
        fn a_component_with_no_escape_is_borrowed(text in any::<String>()) {
            let escaped = text.contains(['%', '+']);
            prop_assert_eq!(matches!(decode_query_component(&text), Cow::Owned(_)), escaped);
        }

        #[test]
        fn encoded_pairs_decode_in_their_order(
            pairs in prop::collection::vec((any::<String>(), any::<String>()), 0..8),
            plus in any::<bool>(),
        ) {
            let query = pairs
                .iter()
                .map(|(key, value)| format!("{}={}", form_encode(key, plus), form_encode(value, plus)))
                .collect::<Vec<_>>()
                .join("&");
            let decoded: Vec<(String, String)> = query_pairs(&query)
                .map(|(key, value)| (key.into_owned(), value.into_owned()))
                .collect();
            prop_assert_eq!(decoded, pairs);
        }

        /// One pass gives each count that a pass for each name gives.
        #[test]
        fn query_sent_lens_equal_the_lens_of_one_pass_for_each_name(
            query in raw_query(),
            max_length in 0usize..8,
        ) {
            let mut lens = QuerySentLens::new(&query, max_length);
            let names: Vec<Cow<'_, str>> = raw_query_pairs(&query)
                .map(|(key, _)| decode_query_component(key))
                .chain([Cow::Borrowed("absent")])
                .collect();
            for name in &names {
                prop_assert_eq!(lens.last(name), query_value_lens(&query, name).last());
                prop_assert_eq!(
                    lens.first_over(name),
                    query_value_lens(&query, name).find(|&len| len > max_length)
                );
            }
        }

        #[test]
        fn percent_decoded_len_counts_the_decoded_bytes(raw in raw_bytes()) {
            prop_assert_eq!(percent_decoded_len(&raw), urlencoding::decode_binary(&raw).len());
        }

        #[test]
        fn a_latin1_component_decodes_as_django_decodes_it(raw in raw_bytes()) {
            prop_assert_eq!(decode_latin1_query_component(&raw), django_latin1_component(&raw));
        }

        /// A path param decodes `%XX` only. A `+` stays a `+`.
        #[test]
        fn an_encoded_path_param_decodes_to_its_text(text in any::<String>()) {
            let encoded = urlencoding::encode(&text).into_owned();
            prop_assert_eq!(decode_path_param(&encoded), text.as_str());
            let plain = text.replace('%', "");
            prop_assert!(matches!(decode_path_param(&plain), Cow::Borrowed(value) if value == plain));

            let mut params = AHashMap::from_iter([("value".to_string(), encoded)]);
            decode_path_params(&mut params);
            prop_assert_eq!(&params["value"], &text);

            let mut params = AHashMap::from_iter([("value".to_string(), text.replace('%', ""))]);
            let unchanged = params["value"].clone();
            decode_path_params(&mut params);
            prop_assert_eq!(&params["value"], &unchanged);
        }
    }
}
