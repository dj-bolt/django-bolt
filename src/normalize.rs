//! The first step of each request: the header size limit when it is set, the
//! check of the `Host` header and of the request target, and the merge of
//! repeated slashes. It runs before routing, for each route, mount, WebSocket
//! handshake, file and 404, and without the GIL.
//!
//! The merge bypasses Actix's path allocation and regex for paths without
//! repeated slashes.

use std::rc::Rc;
use std::sync::Arc;
use std::task::{Context, Poll};

use actix_web::body::BoxBody;
use actix_web::dev::{Service, ServiceRequest, ServiceResponse, Transform};
use actix_web::http::header::{HOST, HeaderMap};
use actix_web::http::{Method, StatusCode, Uri, Version};
use actix_web::middleware::{NormalizePath, TrailingSlash};
use actix_web::{Error, HttpResponse, web};
use bolt_core::request_pipeline::{is_valid_host, target_names_host};
use bolt_core::responses;
use bolt_core::state::AppState;
use futures_util::future::{Either, LocalBoxFuture};

use crate::error_formatter::{Formatted, format_error_response};

pub struct MergeSlashes {
    max_header_size: Option<usize>,
}

impl MergeSlashes {
    /// `max_header_size` is `BOLT_MAX_HEADER_SIZE`, or None when it is not set.
    pub fn new(max_header_size: Option<usize>) -> Self {
        Self { max_header_size }
    }
}

pub struct MergeSlashesService<S>
where
    NormalizePath: Transform<Rc<S>, ServiceRequest>,
{
    service: Rc<S>,
    normalized: <NormalizePath as Transform<Rc<S>, ServiceRequest>>::Transform,
    max_header_size: Option<usize>,
}

impl<S> Transform<S, ServiceRequest> for MergeSlashes
where
    S: Service<ServiceRequest, Response = ServiceResponse<BoxBody>, Error = Error> + 'static,
    S::Future: 'static,
{
    type Response = ServiceResponse<BoxBody>;
    type Error = Error;
    type InitError = ();
    type Transform = MergeSlashesService<S>;
    type Future = LocalBoxFuture<'static, Result<Self::Transform, Self::InitError>>;

    fn new_transform(&self, service: S) -> Self::Future {
        let max_header_size = self.max_header_size;
        Box::pin(async move {
            let service = Rc::new(service);
            let normalized = NormalizePath::new(TrailingSlash::MergeOnly)
                .new_transform(service.clone())
                .await?;
            Ok(MergeSlashesService {
                service,
                normalized,
                max_header_size,
            })
        })
    }
}

impl<S> Service<ServiceRequest> for MergeSlashesService<S>
where
    S: Service<ServiceRequest, Response = ServiceResponse<BoxBody>, Error = Error>,
    S::Future: 'static,
{
    type Response = ServiceResponse<BoxBody>;
    type Error = Error;
    // A request that passes the checks takes the right side: the future of
    // the inner service, with no box.
    type Future = Either<LocalBoxFuture<'static, Result<Self::Response, Error>>, S::Future>;

    fn poll_ready(&self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.service.poll_ready(cx)
    }

    fn call(&self, request: ServiceRequest) -> Self::Future {
        if let Some(response) = check_request_head(
            request.version(),
            request.method(),
            request.uri(),
            request.headers(),
            self.max_header_size,
        ) {
            return Either::Left(reject(request, response));
        }
        Either::Right(
            if request
                .path()
                .as_bytes()
                .windows(2)
                .any(|pair| pair == b"//")
            {
                self.normalized.call(request)
            } else {
                self.service.call(request)
            },
        )
    }
}

/// The answer to a request head that fails a check, or None when it passes.
///
/// The checks are the header size limit when it is set, the `Host` value and
/// the request target. `TestClient` runs them on a WebSocket handshake too.
#[inline]
pub fn check_request_head(
    version: Version,
    method: &Method,
    uri: &Uri,
    headers: &HeaderMap,
    max_header_size: Option<usize>,
) -> Option<HttpResponse> {
    // Without the setting, the limits of actix-http apply: at most 96
    // headers and a head of 128 KiB. Bolt makes no pass over the headers.
    if let Some(limit) = max_header_size
        && headers.iter().any(|(_, value)| value.len() > limit)
    {
        return Some(responses::error_431(limit));
    }
    // actix-http has its limit of 96 headers for HTTP/1 only.
    if version == Version::HTTP_2 && headers.len() > MAX_HEADERS {
        return Some(too_many_headers());
    }
    // RFC 9112, section 3.2: a server must answer 400 to an invalid
    // `Host`. actix-http answers 400 to an HTTP/1.1 request with no
    // `Host` or with two. An HTTP/1.0 request can have no `Host`.
    let mut hosts = headers.get_all(HOST);
    let host = hosts.next().map(|host| host.as_bytes());
    if host.is_some_and(|host| !is_valid_host(host)) {
        return Some(responses::error_400_invalid_host());
    }
    // An HTTP/2 request can have two `Host` lines. Django reads the last
    // one, so the checks of the first one are not sufficient.
    if hosts.next().is_some() {
        return Some(responses::error_400_invalid_host());
    }
    // An origin-form target has no authority. The authority form of
    // CONNECT names a tunnel, not a resource: CONNECT gets 501 later.
    if uri.authority().is_some() && method != Method::CONNECT && !target_names_host(uri, host) {
        return Some(responses::error_400_invalid_target());
    }
    None
}

/// The most headers of a request, as in actix-http for HTTP/1.
const MAX_HEADERS: usize = 96;

/// The answer of actix-http to a head with too many headers: 431 with no body.
#[cold]
fn too_many_headers() -> HttpResponse {
    HttpResponse::build(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE).finish()
}

/// Send `response` through the error formatter of the app, and write its
/// access-log line. The future waits for an async formatter that suspends.
#[cold]
fn reject(
    request: ServiceRequest,
    mut response: HttpResponse,
) -> LocalBoxFuture<'static, Result<ServiceResponse<BoxBody>, Error>> {
    Box::pin(async move {
        if let Some(state) = request.app_data::<web::Data<Arc<AppState>>>() {
            response = match format_error_response(response, request.request(), state, None) {
                Formatted::Ready(response) => response,
                Formatted::Pending(pending) => pending.await,
            };
            crate::handler::log_refused_request(
                state,
                request.request(),
                response.status().as_u16(),
            );
        }
        Ok(request.into_response(response))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_web::test::TestRequest;

    fn status(request: TestRequest) -> Option<StatusCode> {
        let request = request.to_http_request();
        check_request_head(
            request.version(),
            request.method(),
            request.uri(),
            request.headers(),
            None,
        )
        .map(|response| response.status())
    }

    /// HTTP/2 has no limit of one `Host`, and Django reads the last value.
    #[test]
    fn a_request_with_two_host_values_gets_400() {
        let hosts = |first: &'static str, second: &'static str| {
            TestRequest::get()
                .version(Version::HTTP_2)
                .append_header(("host", first))
                .append_header(("host", second))
        };
        for (first, second) in [
            ("good.example", "good.example"),
            ("good.example", "user@evil.example"),
            ("user@evil.example", "good.example"),
        ] {
            assert_eq!(status(hosts(first, second)), Some(StatusCode::BAD_REQUEST));
        }
    }

    /// actix-http has the limit of 96 headers for HTTP/1 only.
    #[test]
    fn an_http2_request_can_have_96_headers_and_not_97() {
        let request = |count: usize| {
            (0..count).fold(TestRequest::get().version(Version::HTTP_2), |request, i| {
                request.append_header((format!("x-h{i}"), "v"))
            })
        };
        assert_eq!(status(request(96)), None);
        assert_eq!(
            status(request(97)),
            Some(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE)
        );
    }
}
