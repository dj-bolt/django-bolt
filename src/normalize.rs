//! The first step of each request: the check of the `Host` header, and the
//! merge of repeated slashes.
//!
//! The merge bypasses Actix's path allocation and regex for paths without
//! repeated slashes.

use std::rc::Rc;
use std::sync::Arc;
use std::task::{Context, Poll};

use actix_web::body::BoxBody;
use actix_web::dev::{Service, ServiceRequest, ServiceResponse, Transform};
use actix_web::http::header::HOST;
use actix_web::middleware::{NormalizePath, TrailingSlash};
use actix_web::{Error, web};
use bolt_core::request_pipeline::is_valid_host;
use bolt_core::responses;
use bolt_core::state::AppState;
use futures_util::future::{Either, LocalBoxFuture, Ready, ready};

pub struct MergeSlashes;

pub struct MergeSlashesService<S>
where
    NormalizePath: Transform<Rc<S>, ServiceRequest>,
{
    service: Rc<S>,
    normalized: <NormalizePath as Transform<Rc<S>, ServiceRequest>>::Transform,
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
        Box::pin(async move {
            let service = Rc::new(service);
            let normalized = NormalizePath::new(TrailingSlash::MergeOnly)
                .new_transform(service.clone())
                .await?;
            Ok(MergeSlashesService {
                service,
                normalized,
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
        // RFC 9112, section 3.2: a server must answer 400 to an invalid
        // `Host`. actix-http answers 400 to an HTTP/1.1 request with no
        // `Host` or with two. An HTTP/1.0 request can have no `Host`.
        if let Some(host) = request.headers().get(HOST)
            && !is_valid_host(host.as_bytes())
        {
            return Either::Left(ready(Ok(invalid_host(request))));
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

/// The 400 of an invalid `Host`, through the error formatter of the app.
#[cold]
fn invalid_host(request: ServiceRequest) -> ServiceResponse<BoxBody> {
    let mut response = responses::error_400_invalid_host();
    if let Some(state) = request.app_data::<web::Data<Arc<AppState>>>() {
        response =
            crate::error_formatter::format_error_response(response, request.request(), state);
    }
    request.into_response(response)
}
