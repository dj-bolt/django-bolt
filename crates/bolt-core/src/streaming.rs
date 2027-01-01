use actix_web::web::Bytes;
use futures_util::{Stream, StreamExt, stream};
use pyo3::IntoPyObjectExt;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyByteArray, PyDict, PyMemoryView, PyModule, PyString};
use pyo3_async_runtimes::TaskLocals;
use std::ffi::CString;
use std::pin::Pin;
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};
use tokio::sync::mpsc;
use tokio::sync::mpsc::error::TrySendError;

use crate::settings::{DjangoSettings, env_positive_int, env_var};
use crate::state::ACTIVE_SYNC_STREAMING_THREADS;
// Streaming uses direct_stream only in higher-level handler; not directly here

// Buffer pool imports removed (unused)

// Note: buffer pool removed during modularization; reintroduce if needed for micro-alloc tuning

#[inline(always)]
pub fn convert_python_chunk(value: &Bound<'_, PyAny>) -> Option<Bytes> {
    // Zero-copy path: PyBackedBytes holds a reference to the Python bytes object.
    // Bytes::from_owner wraps it without memcpy.
    if let Ok(backed) = value.extract::<PyBackedBytes>() {
        return Some(Bytes::from_owner(backed));
    }
    if let Ok(py_bytearray) = value.cast::<PyByteArray>() {
        // bytearray is mutable so we must copy
        return Some(Bytes::copy_from_slice(unsafe { py_bytearray.as_bytes() }));
    }
    if let Ok(py_str) = value.cast::<PyString>() {
        if let Ok(s) = py_str.to_str() {
            return Some(Bytes::from(s.to_owned()));
        }
        let s = py_str.to_string_lossy().into_owned();
        return Some(Bytes::from(s.into_bytes()));
    }
    if let Ok(memory_view) = value.cast::<PyMemoryView>()
        && let Ok(bytes_obj) = memory_view.call_method0("tobytes")
        && let Ok(backed) = bytes_obj.extract::<PyBackedBytes>()
    {
        return Some(Bytes::from_owner(backed));
    }
    let py = value.py();
    if value
        .hasattr(pyo3::intern!(py, "__bytes__"))
        .unwrap_or(false)
        && let Ok(buffer) = value.call_method0(pyo3::intern!(py, "__bytes__"))
        && let Ok(backed) = buffer.extract::<PyBackedBytes>()
    {
        return Some(Bytes::from_owner(backed));
    }
    if let Ok(py_str) = value.str() {
        let s = py_str.to_string_lossy().into_owned();
        return Some(Bytes::from(s.into_bytes()));
    }
    None
}

/// Logger of errors that a streaming body raises after the response started.
const STREAM_LOGGER: &str = "django_bolt.streaming";
const STREAM_ERROR_MESSAGE: &str =
    "The body of a streaming response raised an error. The response body ends here.";

/// Log an error of a streaming body with its traceback.
///
/// The status and headers are already sent, so the client gets a short body.
/// The log is the only record of the error.
fn log_stream_error(py: Python<'_>, err: &PyErr) {
    let logged = (|| -> PyResult<()> {
        let logger = py
            .import(pyo3::intern!(py, "logging"))?
            .call_method1(pyo3::intern!(py, "getLogger"), (STREAM_LOGGER,))?;
        let kwargs = PyDict::new(py);
        kwargs.set_item(pyo3::intern!(py, "exc_info"), err.value(py))?;
        logger.call_method(
            pyo3::intern!(py, "error"),
            (STREAM_ERROR_MESSAGE,),
            Some(&kwargs),
        )?;
        Ok(())
    })();
    if let Err(log_err) = logged {
        eprintln!("[django-bolt] {STREAM_ERROR_MESSAGE} {err}. Logging failed: {log_err}");
    }
}

const ASYNC_STREAM_FORWARDER: &str = r#"
import asyncio
import functools
import inspect
import logging

GENERATOR_DISCONNECT_GRACE = 1.0

class Disconnect:
    task = None
    disconnected = False
    timer = None

    def cancel(self):
        self.disconnected = True
        if self.task is None:
            return
        if self.is_generator:
            # A generator can await cleanup inside its last __anext__ call.
            # Give it time to finish, but still cancel a read that waits forever.
            self.timer = asyncio.get_running_loop().call_later(GENERATOR_DISCONNECT_GRACE, self.task.cancel)
        else:
            self.task.cancel()

def schedule(loop, context, gen, sender):
    disconnect = Disconnect()
    coro = forward(gen, sender, disconnect)
    loop.call_soon_threadsafe(loop._start_stream_task, coro, context=context)
    return functools.partial(loop.call_soon_threadsafe, disconnect.cancel)

async def forward(gen, sender, disconnect):
    logger = logging.getLogger("django_bolt.streaming")
    iterator = None
    try:
        # Resolve the iterator even on an early disconnect so finally can close it.
        iterator = gen.__aiter__() if hasattr(gen, "__aiter__") else gen
        if disconnect.disconnected:
            return
        disconnect.is_generator = inspect.isasyncgen(iterator)
        disconnect.task = asyncio.current_task()
        while True:
            item = await iterator.__anext__()
            should_continue = sender.send(item)
            if inspect.isawaitable(should_continue):
                should_continue = await should_continue
            if should_continue:
                continue
            break
    except StopAsyncIteration:
        pass
    except Exception:
        # The status and headers are already sent. End the body and log the error.
        logger.exception("The body of a streaming response raised an error. The response body ends here.")
    finally:
        # A disconnect during aclose must not interrupt cleanup.
        disconnect.task = None
        if disconnect.timer is not None:
            disconnect.timer.cancel()
        try:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                maybe_awaitable = aclose()
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable
        except Exception:
            logger.warning("Closing the body of a streaming response raised an error.", exc_info=True)
        sender.close()
"#;

#[pyclass]
struct AsyncStreamSender {
    locals: TaskLocals,
    #[expect(
        clippy::type_complexity,
        reason = "the Option lets close() drop the sender, which ends the stream"
    )]
    tx: Arc<Mutex<Option<mpsc::Sender<Result<Bytes, std::io::Error>>>>>,
}

#[pymethods]
impl AsyncStreamSender {
    fn send(&mut self, item: Py<PyAny>) -> PyResult<Py<PyAny>> {
        Python::attach(|py| {
            let bytes = convert_python_chunk(item.bind(py)).ok_or_else(|| {
                pyo3::exceptions::PyTypeError::new_err(
                    "StreamingResponse async iterator yielded an unsupported chunk type",
                )
            })?;
            let tx = self.tx.lock().unwrap().as_ref().cloned();
            let Some(tx) = tx else {
                return false.into_py_any(py);
            };

            // try_send consumes the value, so we only clone if the channel is
            // full and we need to retry with the async path.
            match tx.try_send(Ok(bytes)) {
                Ok(()) => true.into_py_any(py),
                Err(TrySendError::Full(Ok(bytes))) => {
                    pyo3_async_runtimes::tokio::future_into_py_with_locals(
                        py,
                        self.locals.clone(),
                        async move { Ok(tx.send(Ok(bytes)).await.is_ok()) },
                    )
                    .map(Bound::unbind)
                }
                Err(TrySendError::Full(_) | TrySendError::Closed(_)) => false.into_py_any(py),
            }
        })
    }

    fn close(&mut self) {
        self.tx.lock().unwrap().take();
    }
}

fn get_async_stream_forwarder(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    static FORWARDER_MODULE: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

    let module = FORWARDER_MODULE.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        let code = CString::new(ASYNC_STREAM_FORWARDER).expect("valid async stream forwarder");
        let file = CString::new("django_bolt/async_stream_forwarder.py").expect("valid filename");
        let name = CString::new("django_bolt_async_stream_forwarder").expect("valid module name");
        Ok(
            PyModule::from_code(py, code.as_c_str(), file.as_c_str(), name.as_c_str())?
                .into_any()
                .unbind(),
        )
    })?;

    Ok(module.bind(py))
}

/// Drop the callback at EOF. If the client leaves first, wake a pending Python read.
struct StreamDisconnect(Option<Py<PyAny>>);

impl Drop for StreamDisconnect {
    fn drop(&mut self) {
        if let Some(cancel) = self.0.take() {
            Python::try_attach(|py| {
                if let Err(err) = cancel.call0(py) {
                    err.write_unraisable(py, None);
                }
            });
        }
    }
}

fn schedule_async_stream_forwarder(
    py: Python<'_>,
    content: &Py<PyAny>,
    tx: mpsc::Sender<Result<Bytes, std::io::Error>>,
) -> PyResult<Py<PyAny>> {
    // The forwarder MUST run on this thread's WorkerLoop — the loop that
    // runs async HTTP dispatch — not on the selector/compat loop. A streaming
    // generator awaiting an asyncio primitive (future, queue, lock) that a
    // normally-dispatched handler resolves would otherwise wait on a
    // cross-loop wakeup that never fires: `Future.set_result` wakes waiters
    // via a plain same-loop `call_soon`, which does not rouse a foreign
    // loop's selector. (Regression seen as bolt-mcp sampling hanging: the
    // SSE tool's future lived on uvloop, the client's reply POST ran on the
    // WorkerLoop.)
    let locals = bolt_loop::worker_task_locals(py)?;
    let sender = Py::new(
        py,
        AsyncStreamSender {
            locals: locals.clone(),
            tx: Arc::new(Mutex::new(Some(tx))),
        },
    )?;
    let forwarder = get_async_stream_forwarder(py)?;
    forwarder
        .call_method1(
            pyo3::intern!(py, "schedule"),
            (
                locals.event_loop(py),
                locals.context(py),
                content.bind(py),
                sender,
            ),
        )
        .map(Bound::unbind)
}

/// Streaming limits, read once at startup.
#[derive(Clone, Copy, Debug)]
pub struct StreamConfig {
    /// Items a sync generator sends per batch (`DJANGO_BOLT_STREAM_SYNC_BATCH_SIZE`).
    pub sync_batch_size: usize,
    /// Chunks the channel to the response holds (`DJANGO_BOLT_STREAM_CHANNEL_CAPACITY`).
    pub channel_capacity: usize,
    /// Maximum concurrent sync streaming threads.
    pub max_sync_threads: u64,
}

impl StreamConfig {
    /// Read the streaming limits. An invalid environment variable or setting
    /// raises `ImproperlyConfigured`.
    ///
    /// The maximum of sync streaming threads comes from (in order of precedence):
    /// 1. Environment variable: DJANGO_BOLT_MAX_SYNC_STREAMING_THREADS
    /// 2. Django setting: BOLT_MAX_SYNC_STREAMING_THREADS
    /// 3. Default: 1000
    pub fn read(settings: &DjangoSettings<'_>) -> PyResult<Self> {
        let py = settings.py();
        let max_sync_threads = match env_var(
            py,
            "DJANGO_BOLT_MAX_SYNC_STREAMING_THREADS",
            "an int of 1 or more",
            |n: &u64| *n >= 1,
        )? {
            Some(n) => n,
            None => settings.positive_int("BOLT_MAX_SYNC_STREAMING_THREADS", 1000)?,
        };
        Ok(Self {
            sync_batch_size: env_positive_int(py, "DJANGO_BOLT_STREAM_SYNC_BATCH_SIZE", 5)?,
            channel_capacity: env_positive_int(py, "DJANGO_BOLT_STREAM_CHANNEL_CAPACITY", 32)?,
            max_sync_threads,
        })
    }
}

/// Create a stream with the configured batch size
pub fn create_python_stream(
    content: Py<PyAny>,
    is_async_generator: bool,
    config: StreamConfig,
) -> Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>> {
    create_python_stream_with_config(content, is_async_generator, config)
}

/// Create a stream for SSE that sends items immediately (batch_size=1)
/// with optional keep-alive pings when idle and optional per-event
/// compression (any codec from [`StreamCodec`]).
pub fn create_sse_stream(
    content: Py<PyAny>,
    is_async_generator: bool,
    ping_interval: Option<f64>,
    codec: Option<crate::streaming_compression::StreamCodec>,
    config: StreamConfig,
) -> Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>> {
    let sse_config = StreamConfig {
        sync_batch_size: 1,
        ..config
    };
    let inner = create_python_stream_with_config(content, is_async_generator, sse_config);

    let with_keepalive: Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>> =
        match ping_interval {
            Some(interval) if interval > 0.0 => Box::pin(keepalive_stream(inner, interval)),
            _ => inner,
        };

    maybe_wrap_codec(with_keepalive, codec)
}

/// Wrap a chunk stream with per-chunk compression when a codec is provided.
/// Pass-through when `codec` is `None`. Compression runs **after** any
/// keep-alive injection so ping frames are also flushed.
pub fn maybe_wrap_codec(
    inner: Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>>,
    codec: Option<crate::streaming_compression::StreamCodec>,
) -> Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>> {
    match codec {
        Some(c) => Box::pin(crate::streaming_compression::EncoderStream::new(inner, c)),
        None => inner,
    }
}

/// Wrap a stream with keep-alive ping injection.
/// Emits `: ping\n\n` when the inner stream is idle for `interval_secs`.
fn keepalive_stream(
    inner: Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>>,
    interval_secs: f64,
) -> impl Stream<Item = Result<Bytes, std::io::Error>> + Send {
    let duration = std::time::Duration::from_secs_f64(interval_secs);
    let keepalive_bytes: Bytes = Bytes::from_static(b": ping\n\n");

    stream::unfold(
        (inner, duration, keepalive_bytes),
        |(mut inner, duration, keepalive_bytes)| async move {
            match tokio::time::timeout(duration, inner.next()).await {
                Ok(Some(item)) => Some((item, (inner, duration, keepalive_bytes))),
                Ok(None) => None,
                Err(_) => Some((
                    Ok(keepalive_bytes.clone()),
                    (inner, duration, keepalive_bytes),
                )),
            }
        },
    )
}

/// Internal function with configurable batch sizes
fn create_python_stream_with_config(
    content: Py<PyAny>,
    is_async_from_metadata: bool,
    config: StreamConfig,
) -> Pin<Box<dyn Stream<Item = Result<Bytes, std::io::Error>> + Send>> {
    let StreamConfig {
        sync_batch_size,
        channel_capacity,
        max_sync_threads,
    } = config;
    // Note: content is guaranteed to be a generator instance (not a callable)
    // because StreamingResponse validates this in Python at instantiation time.
    // The is_async_generator flag was pre-computed from Python's inspect.
    let resolved_target = Python::attach(|py| content.clone_ref(py));
    let is_async_iter = is_async_from_metadata;

    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(channel_capacity);
    let resolved_target_final = Python::attach(|py| resolved_target.clone_ref(py));
    let is_async_final = is_async_iter;

    if is_async_final {
        let start_result = Python::attach(|py| {
            schedule_async_stream_forwarder(py, &resolved_target_final, tx.clone())
        });
        let cancel = match start_result {
            Ok(cancel) => Some(cancel),
            Err(err) => {
                let _ = tx.try_send(Err(std::io::Error::other(format!(
                    "Failed to initialize async stream forwarder: {err}"
                ))));
                None
            }
        };
        drop(tx);

        let s = stream::unfold(
            (rx, StreamDisconnect(cancel)),
            |(mut rx, mut guard)| async move {
                match rx.recv().await {
                    Some(item) => Some((item, (rx, guard))),
                    None => {
                        guard.0.take();
                        None
                    }
                }
            },
        );
        Box::pin(s)
    } else {
        let sync_batch = sync_batch_size;

        // OPTION 3: Use std::thread::spawn() instead of spawn_blocking()
        // This avoids Tokio's blocking thread pool limit entirely
        // Each sync SSE connection runs on its own dedicated OS thread

        // Make tx cloneable for the spawn failure case
        let tx_for_spawn = tx.clone();

        // Check connection limits to prevent thread exhaustion DoS
        let current_threads = ACTIVE_SYNC_STREAMING_THREADS.load(Ordering::Relaxed);

        if current_threads >= max_sync_threads {
            eprintln!(
                "[SSE WARNING] Sync streaming thread limit reached: {} >= {}",
                current_threads, max_sync_threads
            );
            // Spawn async task to send retry directive (can't use blocking_send from runtime)
            tokio::spawn({
                let tx_clone = tx.clone();
                async move {
                    // RFC 6553 Server-Sent Events: send retry directive before closing
                    let retry_directive = b"retry: 30000\n\n";
                    let _ = tx_clone.send(Ok(Bytes::from_static(retry_directive))).await;
                }
            });
            drop(tx);
            let s = stream::unfold(rx, |mut rx| async move {
                rx.recv().await.map(|item| (item, rx))
            });
            return Box::pin(s);
        }

        // Increment active thread counter
        ACTIVE_SYNC_STREAMING_THREADS.fetch_add(1, Ordering::Relaxed);

        // Use Builder::new() to get a Result on thread spawn failure
        match std::thread::Builder::new()
            .name("sync-sse-generator".to_string())
            .spawn(move || {
            // One Python thread state for the life of the thread. Without it,
            // each attach below gets a new state, and thread-local Python state
            // (Django's connections) does not survive from one batch to the next.
            crate::state::pin_python_thread_state();
            let mut iterator: Option<Py<PyAny>> = None;
            let mut batch_buffer = Vec::with_capacity(sync_batch);
            let mut exhausted = false;

            loop {
                batch_buffer.clear();
                let python_exhausted = Python::attach(|py| {
                    if iterator.is_none() {
                        let iter_target = resolved_target_final.clone_ref(py);
                        let bound = iter_target.bind(py);
                        // OPTIMIZATION: Use interned strings for iterator protocol
                        let iter_obj = if bound.hasattr(pyo3::intern!(py, "__next__")).unwrap_or(false) {
                            iter_target
                        } else if bound.hasattr(pyo3::intern!(py, "__iter__")).unwrap_or(false) {
                            match bound.call_method0(pyo3::intern!(py, "__iter__")) {
                                Ok(it) => it.unbind(),
                                Err(err) => {
                                    log_stream_error(py, &err);
                                    return true;
                                }
                            }
                        } else {
                            return true;
                        };
                        iterator = Some(iter_obj);
                    }
                    let it = iterator.as_ref().unwrap().bind(py);
                    for _ in 0..sync_batch {
                        match it.call_method0(pyo3::intern!(py, "__next__")) {
                            Ok(value) => {
                                if let Some(bytes) = super::streaming::convert_python_chunk(&value)
                                {
                                    batch_buffer.push(bytes);
                                }
                            }
                            Err(err) => {
                                // Any error ends the body. An iterator that is not a
                                // generator could go on after an error. Do not call it again.
                                if !err.is_instance_of::<pyo3::exceptions::PyStopIteration>(py) {
                                    log_stream_error(py, &err);
                                }
                                return true;
                            }
                        }
                    }
                    false
                });
                if python_exhausted {
                    exhausted = true;
                }
                if batch_buffer.is_empty() && exhausted {
                    break;
                }
                for bytes in batch_buffer.drain(..) {
                    // Use blocking_send which works from non-async context
                    if tx.blocking_send(Ok(bytes)).is_err() {
                        // Client disconnected - close the generator to run cleanup code
                        if let Some(ref iter) = iterator {
                            Python::attach(|py| {
                                // OPTIMIZATION: Use interned string for close
                                match iter.bind(py).call_method0(pyo3::intern!(py, "close")) {
                                    Ok(_) => {},
                                    Err(e) => {
                                        eprintln!("[SSE WARNING] Error during sync generator cleanup on client disconnect: {}", e);
                                    }
                                }
                            });
                        }
                        exhausted = true;
                        break;
                    }
                }
                if exhausted {
                    break;
                }
            }

            // Ensure sync generator cleanup runs
            if let Some(ref iter) = iterator {
                Python::attach(|py| {
                    // OPTIMIZATION: Use interned string for close
                    match iter.bind(py).call_method0(pyo3::intern!(py, "close")) {
                        Ok(_) => {},
                        Err(e) => {
                            eprintln!("[SSE WARNING] Error during sync generator cleanup at end of stream: {}", e);
                        }
                    }
                });
            }
            // This thread exists for one response. A database connection that
            // the body opened would stay open until garbage collection, and a
            // pooled one would hold a pool slot for the life of the process.
            Python::attach(|py| {
                let closed = py
                    .import(pyo3::intern!(py, "django_bolt.concurrency"))
                    .and_then(|module| module.call_method0(pyo3::intern!(py, "close_stream_connections")));
                if let Err(e) = closed {
                    eprintln!("[SSE WARNING] Error closing the database connections of a sync streaming thread: {}", e);
                }
            });
            crate::state::unpin_python_thread_state();
            // Decrement thread counter when thread finishes
            ACTIVE_SYNC_STREAMING_THREADS.fetch_sub(1, Ordering::Relaxed);
        }) {
            Ok(_) => {
                // Thread spawned successfully, SSE will start streaming
            }
            Err(e) => {
                eprintln!("[SSE ERROR] Failed to spawn sync streaming thread: {}", e);
                // Decrement counter since thread spawn failed
                ACTIVE_SYNC_STREAMING_THREADS.fetch_sub(1, Ordering::Relaxed);
                // Spawn async task to send retry directive (can't use blocking_send from runtime)
                tokio::spawn({
                    let tx_clone = tx_for_spawn.clone();
                    async move {
                        // RFC 6553 Server-Sent Events: send retry directive before closing
                        let retry_directive = b"retry: 30000\n\n";
                        let _ = tx_clone.send(Ok(Bytes::from_static(retry_directive))).await;
                    }
                });
                drop(tx_for_spawn);
            }
        }

        // Create simple stream without error state in closure (keeps Stream trait bounds clean)
        let s = stream::unfold(rx, |mut rx| async move {
            rx.recv().await.map(|item| (item, rx))
        });
        Box::pin(s)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disconnect_before_first_read_closes_iterator() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let globals = PyDict::new(py);
            globals.set_item("stream", get_async_stream_forwarder(py)?)?;
            let event_loop = py.import("asyncio")?.call_method0("new_event_loop")?;
            globals.set_item("loop", &event_loop)?;
            let (tx, rx) = mpsc::channel(1);
            let sender = AsyncStreamSender {
                locals: TaskLocals::new(event_loop),
                tx: Arc::new(Mutex::new(Some(tx))),
            };
            globals.set_item("sender", Py::new(py, sender)?)?;
            py.run(
                c"
events = []
class Body:
    def __aiter__(self):
        return self
    async def __anext__(self):
        events.append('read')
        raise StopAsyncIteration
    async def aclose(self):
        events.append('close')

disconnect = stream.Disconnect()
disconnect.cancel()
try:
    loop.run_until_complete(stream.forward(Body(), sender, disconnect))
finally:
    loop.close()
assert events == ['close'], events
",
                Some(&globals),
                None,
            )?;
            assert!(rx.is_closed());
            Ok(())
        })
    }
}
