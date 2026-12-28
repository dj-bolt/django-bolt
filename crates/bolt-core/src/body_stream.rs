//! SPIKE: `request.stream()`, the request body as an async iterator.
//!
//! `web::Payload` is `!Send`, so it stays in the request future on the Actix
//! worker thread. `drive` polls it there, next to the handler, and sends the
//! chunks through a bounded channel. Python holds only the `Send` receiver.

use actix_web::web;
use bytes::Bytes;
use futures_util::{FutureExt, StreamExt};
use pyo3::exceptions::{PyRuntimeError, PyStopAsyncIteration, PyStopIteration};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::future::Future;
use std::sync::Arc;
use tokio::sync::{Mutex, mpsc};

/// Chunks that can wait for the handler. The largest chunk seen in a 200 MiB
/// upload was 256 KiB, so this holds about 1 MiB for one request at most.
const CHANNEL_CAPACITY: usize = 4;

pub enum BodyMessage {
    Chunk(Bytes),
    End,
    TooLarge,
    ReadError(String),
}

pub type BodySender = mpsc::Sender<BodyMessage>;

struct Receiver {
    rx: mpsc::Receiver<BodyMessage>,
    ended: bool,
}

impl Receiver {
    /// The next chunk, or None at the end. A channel that closes with no
    /// `End` means that the request future is gone: the client disconnected.
    fn read(&mut self, message: Option<BodyMessage>) -> PyResult<Option<Bytes>> {
        match message {
            Some(BodyMessage::Chunk(chunk)) => Ok(Some(chunk)),
            Some(BodyMessage::End) => {
                self.ended = true;
                Ok(None)
            }
            Some(BodyMessage::TooLarge) => Err(python_error("RequestBodyTooLarge", None)),
            Some(BodyMessage::ReadError(text)) => Err(python_error("ClientDisconnect", Some(text))),
            None if self.ended => Ok(None),
            None => Err(python_error("ClientDisconnect", None)),
        }
    }
}

fn python_error(class: &str, detail: Option<String>) -> PyErr {
    Python::attach(|py| {
        let make = || {
            let class = py.import("django_bolt.exceptions")?.getattr(class)?;
            match detail {
                Some(detail) => class.call1((detail,)),
                None => class.call0(),
            }
        };
        make().map_or_else(|err| err, PyErr::from_value)
    })
}

/// The object that `request.stream()` returns.
#[pyclass(frozen)]
pub struct BodyStream {
    receiver: Arc<Mutex<Receiver>>,
}

impl BodyStream {
    pub fn channel() -> (BodySender, Self) {
        let (tx, rx) = mpsc::channel(CHANNEL_CAPACITY);
        let receiver = Arc::new(Mutex::new(Receiver { rx, ended: false }));
        (tx, Self { receiver })
    }

    /// The stream of a body that is already in memory: one chunk.
    pub fn buffered(body: &[u8]) -> Self {
        let (tx, stream) = Self::channel();
        if !body.is_empty() {
            let _ = tx.try_send(BodyMessage::Chunk(Bytes::copy_from_slice(body)));
        }
        let _ = tx.try_send(BodyMessage::End);
        stream
    }
}

#[pymethods]
impl BodyStream {
    fn __aiter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __anext__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        // A chunk that already waits needs no asyncio future and no loop trip.
        if let Ok(mut receiver) = self.receiver.try_lock() {
            match receiver.rx.try_recv() {
                Err(mpsc::error::TryRecvError::Empty) => {}
                message => {
                    return match receiver.read(message.ok())? {
                        Some(chunk) => {
                            let chunk = PyBytes::new(py, &chunk).unbind();
                            Ok(Bound::new(py, ReadyChunk { chunk: Some(chunk) })?.into_any())
                        }
                        None => Err(PyStopAsyncIteration::new_err(())),
                    };
                }
            }
        }
        let receiver = self.receiver.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let mut receiver = receiver.lock().await;
            let message = receiver.rx.recv().await;
            match receiver.read(message)? {
                Some(chunk) => Python::attach(|py| Ok(PyBytes::new(py, &chunk).unbind())),
                None => Err(PyStopAsyncIteration::new_err(())),
            }
        })
    }

    fn __iter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    /// The blocking form, for a sync handler on a pool thread or a lane.
    fn __next__(&self, py: Python<'_>) -> PyResult<Option<Py<PyBytes>>> {
        // The body of a sync route is in memory, so it needs no wait.
        if let Ok(mut receiver) = self.receiver.try_lock()
            && let message @ Ok(_) = receiver.rx.try_recv()
        {
            let chunk = receiver.read(message.ok())?;
            return Ok(chunk.map(|chunk| PyBytes::new(py, &chunk).unbind()));
        }
        // This thread must poll the payload, so a wait here would never end.
        if tokio::runtime::Handle::try_current().is_ok() {
            return Err(PyRuntimeError::new_err(
                "request.stream() cannot block the server thread. Use `async for` in an async handler.",
            ));
        }
        let chunk = py.detach(|| {
            let mut receiver = self.receiver.blocking_lock();
            let message = receiver.rx.blocking_recv();
            receiver.read(message)
        })?;
        Ok(chunk.map(|chunk| PyBytes::new(py, &chunk).unbind()))
    }
}

/// An awaitable that is complete: `await` gives the chunk with no suspension.
#[pyclass]
struct ReadyChunk {
    chunk: Option<Py<PyBytes>>,
}

#[pymethods]
impl ReadyChunk {
    fn __await__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __iter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    fn __next__(&mut self) -> PyResult<Py<PyAny>> {
        match self.chunk.take() {
            Some(chunk) => Err(PyStopIteration::new_err((chunk,))),
            None => Err(PyRuntimeError::new_err("cannot reuse an awaited chunk")),
        }
    }
}

/// Run `handler` and send the payload to it at the same time, on this thread.
/// Return when the handler ends, also when it did not read the whole body.
pub async fn drive<F: Future>(
    handler: F,
    mut payload: web::Payload,
    tx: BodySender,
    max_payload_size: usize,
) -> F::Output {
    let pump = async {
        let mut left = max_payload_size;
        loop {
            let message = match payload.next().await {
                Some(Ok(data)) if data.len() > left => BodyMessage::TooLarge,
                Some(Ok(data)) => {
                    left -= data.len();
                    // Backpressure: the payload is not polled while this waits.
                    if tx.send(BodyMessage::Chunk(data)).await.is_err() {
                        break;
                    }
                    continue;
                }
                Some(Err(err)) => BodyMessage::ReadError(err.to_string()),
                None => BodyMessage::End,
            };
            let _ = tx.send(message).await;
            break;
        }
        std::future::pending::<std::convert::Infallible>().await
    };
    let output = tokio::select! {
        biased;
        output = handler => output,
        never = pump => match never {},
    };
    // The drop of a payload tells actix-http to discard the rest. The drop does
    // not wake a dispatcher that backpressure paused, so its connection hangs
    // with a full read buffer. A read wakes it.
    let _ = payload.next().now_or_never();
    output
}
