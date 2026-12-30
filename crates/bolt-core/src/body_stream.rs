//! `request.stream()`: the request body as an iterator of chunks.
//!
//! `web::Payload` is `!Send`, so it stays on the Actix worker thread. The
//! request future polls the `BodyPump` next to the handler, and then next to a
//! streaming response. The pump sends the chunks through a bounded channel.
//! Python holds only the `Send` receiver, so a handler can read the body on the
//! worker loop, on a pool thread or on a request lane.

use actix_web::HttpResponse;
use actix_web::body::{BodySize, BoxBody, MessageBody};
use actix_web::web;
use bytes::Bytes;
use futures_util::stream::Fuse;
use futures_util::{FutureExt, StreamExt};
use pyo3::exceptions::{PyRuntimeError, PyStopAsyncIteration, PyStopIteration};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};
use std::future::Future;
use std::pin::{Pin, pin};
use std::sync::{Arc, OnceLock};
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::sync::{Mutex, mpsc};

/// Chunks that can wait for the handler. The largest chunk seen in a 200 MiB
/// upload was 256 KiB, so this holds about 1 MiB for one request.
const CHANNEL_CAPACITY: usize = 4;

/// How the body ended.
#[derive(Clone, Debug, PartialEq)]
enum BodyEnd {
    Complete,
    TooLarge,
    TimedOut,
    Disconnected(Option<String>),
}

impl BodyEnd {
    /// The end of the iteration, or the exception that the handler gets.
    fn result(&self) -> PyResult<Option<Bytes>> {
        let (class, detail) = match self {
            Self::Complete => return Ok(None),
            Self::TooLarge => ("RequestBodyTooLarge", None),
            Self::TimedOut => ("RequestBodyTimeout", None),
            Self::Disconnected(detail) => ("ClientDisconnect", detail.as_deref()),
        };
        Err(Python::attach(|py| {
            let make = || {
                let class = py.import("django_bolt.exceptions")?.getattr(class)?;
                match detail {
                    Some(detail) => class.call1((detail,)),
                    None => class.call0(),
                }
            };
            make().map_or_else(|err| err, PyErr::from_value)
        }))
    }
}

type Message = Result<Bytes, BodyEnd>;

struct Receiver {
    rx: mpsc::Receiver<Message>,
    started: bool,
    /// A chunk that no reader took: the whole body when it is in memory, or a
    /// chunk that `fill` received.
    next: Option<Bytes>,
    end: Option<BodyEnd>,
}

impl Receiver {
    /// Take a message of the channel. A channel that closes with no end means
    /// that the request is over: the client disconnected, or got its response.
    fn take(&mut self, message: Option<Message>) -> PyResult<Option<Bytes>> {
        self.started = true;
        let end = match message {
            Some(Ok(chunk)) => return Ok(Some(chunk)),
            Some(Err(end)) => end,
            None => BodyEnd::Disconnected(None),
        };
        self.end.insert(end).result()
    }

    /// The next chunk when no wait is necessary.
    fn try_next(&mut self) -> Option<PyResult<Option<Bytes>>> {
        if let Some(body) = self.next.take() {
            return Some(Ok(Some(body)));
        }
        if let Some(end) = &self.end {
            return Some(end.result());
        }
        match self.rx.try_recv() {
            Err(mpsc::error::TryRecvError::Empty) => None,
            message => Some(self.take(message.ok())),
        }
    }

    async fn next(&mut self) -> PyResult<Option<Bytes>> {
        if let Some(chunk) = self.try_next() {
            return chunk;
        }
        let message = self.rx.recv().await;
        self.take(message)
    }

    /// Wait until `try_next` has a result. A cancelled wait loses no chunk.
    async fn fill(&mut self) {
        if self.next.is_none() && self.end.is_none() {
            let message = self.rx.recv().await;
            // `take` keeps the end, and `try_next` gives its exception.
            if let Ok(Some(chunk)) = self.take(message) {
                self.next = Some(chunk);
            }
        }
    }
}

/// Wait for `future` on a thread that is not a server thread. A server thread
/// polls the payload, so a wait there would never end.
fn wait<F>(py: Python<'_>, what: &str, future: F) -> PyResult<F::Output>
where
    F: Future + Send,
    F::Output: Send,
{
    if tokio::runtime::Handle::try_current().is_ok() {
        return Err(PyRuntimeError::new_err(format!(
            "{what} cannot wait for the request body on the event loop. The route reads \
             request.stream(), so the body arrives in chunks. Use `async for chunk in request.stream()`."
        )));
    }
    Ok(py.detach(|| pyo3_async_runtimes::tokio::get_runtime().block_on(future)))
}

/// The object that `request.stream()` returns.
#[pyclass(frozen)]
pub struct BodyStream {
    receiver: Arc<Mutex<Receiver>>,
    /// The whole body, when a middleware read `request.body` before the handler.
    loaded: Arc<OnceLock<Bytes>>,
}

impl BodyStream {
    fn channel() -> (mpsc::Sender<Message>, Self) {
        let (tx, rx) = mpsc::channel(CHANNEL_CAPACITY);
        let receiver = Receiver {
            rx,
            started: false,
            next: None,
            end: None,
        };
        let stream = Self {
            receiver: Arc::new(Mutex::new(receiver)),
            loaded: Arc::default(),
        };
        (tx, stream)
    }

    /// The stream of a body that is in memory: one chunk.
    pub fn buffered(body: Bytes) -> Self {
        let receiver = Receiver {
            rx: mpsc::channel(1).1,
            started: true,
            next: (!body.is_empty()).then(|| body.clone()),
            end: Some(BodyEnd::Complete),
        };
        Self {
            receiver: Arc::new(Mutex::new(receiver)),
            loaded: Arc::new(body.into()),
        }
    }

    /// Whether the whole body is in memory.
    pub fn is_loaded(&self) -> bool {
        self.loaded.get().is_some()
    }

    /// Read the whole body into memory. `request.stream()` then gives it as one chunk.
    fn load_future(&self) -> impl Future<Output = PyResult<()>> + Send + 'static {
        let receiver = self.receiver.clone();
        let loaded = self.loaded.clone();
        async move {
            let mut receiver = receiver.lock().await;
            if loaded.get().is_some() {
                return Ok(());
            }
            if receiver.started {
                return Err(PyRuntimeError::new_err(
                    "request.body is not available after a read of request.stream().",
                ));
            }
            let mut body = Vec::new();
            while let Some(chunk) = receiver.next().await? {
                body.extend_from_slice(&chunk);
            }
            let body = Bytes::from(body);
            receiver.next = (!body.is_empty()).then(|| body.clone());
            let _ = loaded.set(body);
            Ok(())
        }
    }

    pub fn load(&self, py: Python<'_>) -> PyResult<&Bytes> {
        if self.loaded.get().is_none() {
            wait(py, "request.body", self.load_future())??;
        }
        Ok(self.loaded.get().expect("load_future set the body"))
    }
}

#[pymethods]
impl BodyStream {
    fn __aiter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __anext__(&self) -> NextChunk {
        NextChunk {
            receiver: self.receiver.clone(),
            wait: None,
            done: false,
        }
    }

    fn __iter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    /// The blocking form, for sync code on a pool thread or on a request lane.
    fn __next__(&self, py: Python<'_>) -> PyResult<Option<Py<PyBytes>>> {
        let ready = match self.receiver.try_lock() {
            Ok(mut receiver) => receiver.try_next(),
            Err(_) => None,
        };
        let chunk = match ready {
            Some(chunk) => chunk?,
            None => wait(py, "`for chunk in request.stream()`", async {
                self.receiver.lock().await.next().await
            })??,
        };
        Ok(chunk.map(|chunk| PyBytes::new(py, &chunk).unbind()))
    }

    /// The whole body, for `request.body` of the Django request.
    fn _load<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(PyBytes::new(py, self.load(py)?))
    }
}

/// The awaitable of `__anext__`. It takes a chunk only when it gives the chunk
/// to the `await`, so a cancelled read loses no bytes. A chunk that already
/// waits needs no asyncio future and no loop trip.
#[pyclass]
struct NextChunk {
    receiver: Arc<Mutex<Receiver>>,
    /// The iterator of the asyncio future that waits for a chunk.
    wait: Option<Py<PyAny>>,
    done: bool,
}

#[pymethods]
impl NextChunk {
    fn __await__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __iter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __next__(&mut self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        if self.done {
            return Err(PyRuntimeError::new_err("cannot reuse an awaited chunk"));
        }
        loop {
            if let Some(wait) = &self.wait {
                match wait.call_method0(py, pyo3::intern!(py, "__next__")) {
                    Err(err) if err.is_instance_of::<PyStopIteration>(py) => self.wait = None,
                    result => return result,
                }
            }
            if let Ok(mut receiver) = self.receiver.try_lock()
                && let Some(chunk) = receiver.try_next()
            {
                self.done = true;
                let chunk = chunk?.ok_or_else(|| PyStopAsyncIteration::new_err(()))?;
                return Err(PyStopIteration::new_err((
                    PyBytes::new(py, &chunk).unbind(),
                )));
            }
            let receiver = self.receiver.clone();
            let future = pyo3_async_runtimes::tokio::future_into_py(py, async move {
                receiver.lock().await.fill().await;
                Ok(())
            })?;
            self.wait = Some(
                future
                    .call_method0(pyo3::intern!(py, "__await__"))?
                    .unbind(),
            );
        }
    }

    /// `anext` with a default sends the exception of a cancellation here.
    #[pyo3(signature = (*args))]
    fn throw(&mut self, py: Python<'_>, args: &Bound<'_, PyTuple>) -> PyResult<Py<PyAny>> {
        self.done = true;
        match self.wait.take() {
            Some(wait) => wait.call_method1(py, "throw", args),
            None => Err(PyErr::from_value(args.get_item(0)?)),
        }
    }

    fn close(&mut self) {
        self.done = true;
        self.wait = None;
    }
}

/// A payload that wakes its connection when it drops.
///
/// The drop of a payload tells actix-http to discard the rest of the body. The
/// drop does not wake a dispatcher that backpressure paused, so the connection
/// hangs with a full read buffer (actix-http 3.23.3). A read wakes it.
struct WakingPayload(Fuse<web::Payload>);

impl Drop for WakingPayload {
    fn drop(&mut self) {
        let _ = self.0.next().now_or_never();
    }
}

async fn pump(
    mut payload: WakingPayload,
    tx: mpsc::Sender<Message>,
    max_payload_size: usize,
    timeout: Duration,
) {
    let mut left = max_payload_size;
    let end = loop {
        // The time that the handler takes does not count: the send below waits for it.
        match tokio::time::timeout(timeout, payload.0.next()).await {
            Err(_) => break BodyEnd::TimedOut,
            Ok(None) => break BodyEnd::Complete,
            Ok(Some(Err(err))) => break BodyEnd::Disconnected(Some(err.to_string())),
            Ok(Some(Ok(data))) if data.len() > left => break BodyEnd::TooLarge,
            Ok(Some(Ok(data))) => {
                left -= data.len();
                // Backpressure: nothing polls the payload while this waits.
                if tx.send(Ok(data)).await.is_err() {
                    return;
                }
            }
        }
    };
    let _ = tx.send(Err(end)).await;
}

/// The task that moves the payload into the channel of one `BodyStream`.
/// Its drop ends the stream.
pub struct BodyPump(Option<Pin<Box<dyn Future<Output = ()>>>>);

impl BodyPump {
    pub fn new(
        payload: web::Payload,
        max_payload_size: usize,
        timeout: Duration,
    ) -> (Self, BodyStream) {
        let (tx, stream) = BodyStream::channel();
        // The wrap is here, because a handler that is ready at once drops a pump
        // that did not start.
        let payload = WakingPayload(payload.fuse());
        let pump = pump(payload, tx, max_payload_size, timeout);
        (Self(Some(Box::pin(pump))), stream)
    }

    fn poll(&mut self, cx: &mut Context<'_>) {
        if let Some(pump) = &mut self.0
            && pump.as_mut().poll(cx).is_ready()
        {
            self.0 = None;
        }
    }

    /// Run `future`, and pump the payload until it ends.
    pub async fn drive<F: Future>(&mut self, future: F) -> F::Output {
        let mut future = pin!(future);
        std::future::poll_fn(|cx| {
            let output = future.as_mut().poll(cx);
            if output.is_pending() {
                self.poll(cx);
            }
            output
        })
        .await
    }

    /// Continue to pump while `response` streams, so its generator can read the
    /// request. A response with a complete body drops the rest of the request.
    pub fn attach(self, response: HttpResponse) -> HttpResponse {
        if !matches!(response.body().size(), BodySize::Stream) {
            return response;
        }
        response.map_body(|_, body| BoxBody::new(PumpedBody { body, pump: self }))
    }
}

struct PumpedBody {
    body: BoxBody,
    pump: BodyPump,
}

impl MessageBody for PumpedBody {
    type Error = <BoxBody as MessageBody>::Error;

    fn size(&self) -> BodySize {
        self.body.size()
    }

    fn poll_next(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Bytes, Self::Error>>> {
        self.pump.poll(cx);
        Pin::new(&mut self.body).poll_next(cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_web::FromRequest;
    use actix_web::error::PayloadError;
    use futures_util::Stream;
    use proptest::prelude::*;

    fn payload(stream: impl Stream<Item = Result<Bytes, PayloadError>> + 'static) -> web::Payload {
        let stream: Pin<Box<dyn Stream<Item = Result<Bytes, PayloadError>>>> = Box::pin(stream);
        let mut payload = actix_web::dev::Payload::from(stream);
        let request = actix_web::test::TestRequest::default().to_http_request();
        web::Payload::from_request(&request, &mut payload)
            .into_inner()
            .unwrap()
    }

    /// The bytes that a handler gets, and the end of the stream.
    async fn read(payload: web::Payload, limit: usize, timeout: Duration) -> (Vec<u8>, BodyEnd) {
        let (mut pump, stream) = BodyPump::new(payload, limit, timeout);
        pump.drive(async {
            let mut receiver = stream.receiver.lock().await;
            let mut body = Vec::new();
            loop {
                match receiver.rx.recv().await.expect("the pump sends an end") {
                    Ok(chunk) => body.extend_from_slice(&chunk),
                    Err(end) => return (body, end),
                }
            }
        })
        .await
    }

    fn block_on<F: Future>(future: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap()
            .block_on(future)
    }

    const LONG: Duration = Duration::from_secs(60);

    proptest! {
        #[test]
        fn a_body_arrives_complete_up_to_the_limit(
            chunks in prop::collection::vec(prop::collection::vec(any::<u8>(), 0..64), 0..16),
            limit in 0usize..1024,
        ) {
            let body = chunks.concat();
            let items = chunks.into_iter().map(|chunk| Ok(Bytes::from(chunk)));
            let payload = payload(futures_util::stream::iter(items));
            let (received, end) = block_on(read(payload, limit, LONG));
            if body.len() <= limit {
                prop_assert_eq!(received, body);
                prop_assert_eq!(end, BodyEnd::Complete);
            } else {
                prop_assert!(received.len() <= limit && body.starts_with(&received));
                prop_assert_eq!(end, BodyEnd::TooLarge);
            }
        }
    }

    #[test]
    fn a_body_that_stops_ends_with_a_timeout() {
        let items = futures_util::stream::iter([Ok(Bytes::from_static(b"abc"))]);
        let payload = payload(items.chain(futures_util::stream::pending()));
        let result = block_on(read(payload, 10, Duration::from_millis(10)));
        assert_eq!(result, (b"abc".to_vec(), BodyEnd::TimedOut));
    }

    #[test]
    fn a_payload_error_is_a_disconnect() {
        let payload = payload(futures_util::stream::iter([Err(PayloadError::Incomplete(
            None,
        ))]));
        let (_, end) = block_on(read(payload, 10, LONG));
        assert!(matches!(end, BodyEnd::Disconnected(Some(_))));
    }

    #[test]
    fn a_payload_is_read_one_time_after_a_drop_and_never_after_its_end() {
        let reads = std::rc::Rc::new(std::cell::Cell::new(0));
        let count = reads.clone();
        // `unfold` panics when a poll comes after its end.
        let one_chunk = futures_util::stream::unfold(false, move |done| {
            count.set(count.get() + 1);
            async move { (!done).then(|| (Ok(Bytes::from_static(b"x")), true)) }
        });
        let (_, end) = block_on(read(payload(one_chunk), 10, LONG));
        assert_eq!((end, reads.get()), (BodyEnd::Complete, 2));

        let count = reads.clone();
        let endless = futures_util::stream::repeat_with(move || {
            count.set(count.get() + 1);
            Ok(Bytes::from_static(b"x"))
        });
        // The pump did not start.
        drop(BodyPump::new(payload(endless), 10, LONG));
        assert_eq!(reads.get(), 3);
    }

    #[test]
    fn the_pump_reads_only_what_the_channel_can_hold() {
        let read = std::rc::Rc::new(std::cell::Cell::new(0));
        let count = read.clone();
        let endless = futures_util::stream::repeat_with(move || {
            count.set(count.get() + 1);
            Ok(Bytes::from_static(b"x"))
        });
        let (mut pump, _stream) = BodyPump::new(payload(endless), usize::MAX, LONG);
        block_on(async {
            pump.drive(tokio::time::sleep(Duration::from_millis(10)))
                .await
        });
        assert_eq!(read.get(), CHANNEL_CAPACITY + 1);
    }
}
