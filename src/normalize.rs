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
use actix_web::http::{Method, Uri};
use actix_web::middleware::{NormalizePath, TrailingSlash};
use actix_web::{Error, HttpResponse, web};
use bolt_core::request_pipeline::{is_valid_host, target_names_host};
use bolt_core::responses;
use bolt_core::state::AppState;
use futures_util::future::{Either, LocalBoxFuture, Ready, ready};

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
    type Future = Either<Ready<Result<Self::Response, Error>>, S::Future>;

    fn poll_ready(&self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.service.poll_ready(cx)
    }

    fn call(&self, request: ServiceRequest) -> Self::Future {
        if let Some(response) = check_request_head(
            request.method(),
            request.uri(),
            request.headers(),
            self.max_header_size,
        ) {
            return Either::Left(ready(Ok(reject(request, response))));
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
    // RFC 9112, section 3.2: a server must answer 400 to an invalid
    // `Host`. actix-http answers 400 to an HTTP/1.1 request with no
    // `Host` or with two. An HTTP/1.0 request can have no `Host`.
    let host = headers.get(HOST).map(|host| host.as_bytes());
    if host.is_some_and(|host| !is_valid_host(host)) {
        return Some(responses::error_400_invalid_host());
    }
    // An origin-form target has no authority. The authority form of
    // CONNECT names a tunnel, not a resource: CONNECT gets 501 later.
    if uri.authority().is_some() && method != Method::CONNECT && !target_names_host(uri, host) {
        return Some(responses::error_400_invalid_target());
    }
    None
}

/// Send `response` through the error formatter of the app.
#[cold]
fn reject(request: ServiceRequest, mut response: HttpResponse) -> ServiceResponse<BoxBody> {
    if let Some(state) = request.app_data::<web::Data<Arc<AppState>>>() {
        response =
            crate::error_formatter::format_error_response(response, request.request(), state);
    }
    request.into_response(response)
}
