//! Send a query on a libpq connection that psycopg opened, and read its result.
//!
//! psycopg opens the connection. Thus the connection parameters, TLS, the
//! authentication and the notice handlers are those of psycopg. This module
//! calls the functions of the libpq that psycopg loaded, through their
//! addresses. The wait for the database is on the Tokio reactor, and no
//! Python code runs during it.
//!
//! A connection is in the pipeline mode of libpq. Many statements can be in
//! flight on it at one time, and their results come back in the order of the
//! statements. Each statement has its own sync point, so each is its own
//! transaction, and an error of one statement does not fail the next one.
//! One task for each connection, `drive`, makes every call into libpq.
//!
//! A slow statement holds back each statement behind it. `stalled` tells the
//! pool when the first statement in flight is slow, and the pool then sends
//! the next statement on another connection.
//!
//! Each call into libpq is in a `step`, which holds the lock of the
//! connection. `close` takes the same lock, so libpq gets no call after
//! `close` returns. Python then frees the connection.
//!
//! libpq can call the notice receiver of psycopg in a step, and the receiver
//! takes the GIL. Thus a thread that holds the GIL must not wait for the
//! lock: `cancel` and `close` release the GIL first.

mod bind;

use once_cell::race::OnceBox;
use pyo3::exceptions::{PyMemoryError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{
    PyBool, PyByteArray, PyByteArrayMethods, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString,
    PyTuple,
};
use std::collections::VecDeque;
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::os::fd::{AsRawFd, BorrowedFd, OwnedFd, RawFd};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;
use tokio::io::Interest;
use tokio::io::unix::AsyncFd;
use tokio::runtime::{Builder, Handle, Runtime};

/// Plain asyncio has no Tokio reactor to drive libpq. Share a single I/O
/// thread across those event loops, created only on the first connection.
struct Reactor {
    pid: u32,
    runtime: Runtime,
    after_fork: OnceBox<Reactor>,
}

impl Reactor {
    fn for_process(mut slot: &OnceBox<Self>, pid: u32) -> std::io::Result<Handle> {
        loop {
            // A mutex or a blocking once-cell could be held by a vanished
            // thread after fork. Publish only fully constructed reactors.
            let reactor = slot.get_or_try_init(|| -> std::io::Result<_> {
                let runtime = Builder::new_multi_thread()
                    .worker_threads(1)
                    .thread_name("bolt-orm-io")
                    .enable_io()
                    .build()?;
                Ok(Box::new(Self {
                    pid,
                    runtime,
                    after_fork: OnceBox::new(),
                }))
            })?;
            if reactor.pid == pid {
                return Ok(reactor.runtime.handle().clone());
            }
            // Never use or drop an inherited runtime. Its threads exist
            // only in the parent, and its internal locks may be held.
            slot = &reactor.after_fork;
        }
    }
}

fn connection_runtime(standalone: bool) -> PyResult<Handle> {
    if standalone {
        static REACTOR: OnceBox<Reactor> = OnceBox::new();
        return Ok(Reactor::for_process(&REACTOR, std::process::id())?);
    }
    Handle::try_current().map_err(|_| {
        PyRuntimeError::new_err("a connection needs the Tokio runtime of an event loop")
    })
}

type Conn = *mut c_void;
type Res = *mut c_void;

const PGRES_EMPTY_QUERY: c_int = 0;
const PGRES_COMMAND_OK: c_int = 1;
const PGRES_TUPLES_OK: c_int = 2;
const PGRES_COPY_OUT: c_int = 3;
const PGRES_COPY_IN: c_int = 4;
const PGRES_FATAL_ERROR: c_int = 7;
const PGRES_COPY_BOTH: c_int = 8;
const PGRES_PIPELINE_SYNC: c_int = 10;

/// The codes of `PQresultErrorField`: each field of an error of the server.
const ERROR_FIELDS: &[u8] = b"SVCMDHPpqWstcdnFLR";

/// The kinds of result that `query` gives to Python.
const ROWS: i32 = 0;
const NO_ROWS: i32 = 1;
const SERVER_ERROR: i32 = 2;
const CONNECTION_ERROR: i32 = 3;
const STALE: i32 = 4;
const CANCEL_SENT: i32 = 5;

/// The time in nanoseconds since the first call. Never 0: 0 is "no time".
fn clock() -> u64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_nanos() as u64 + 1
}

/// Declare the libpq functions that this module calls: the table of their
/// addresses, and their names for Python.
macro_rules! libpq {
    ($($field:ident = $name:literal: fn($($argument:ty),*) -> $result:ty;)*) => {
        #[derive(Clone, Copy)]
        struct Api {
            $($field: unsafe extern "C" fn($($argument),*) -> $result,)*
        }

        impl Api {
            fn from_addresses(addresses: &Bound<'_, PyDict>) -> PyResult<Self> {
                Ok(Self {
                    $($field: {
                        let address = address(addresses, $name)?;
                        // SAFETY: the caller gives the address of the libpq
                        // function with this C signature. PQsendPipelineSync
                        // replaces PQpipelineSync on libpq 17 and later.
                        unsafe {
                            std::mem::transmute::<
                                usize,
                                unsafe extern "C" fn($($argument),*) -> $result,
                            >(address)
                        }
                    },)*
                })
            }
        }

        const FUNCTIONS: &[&str] = &[$($name),*];
    };
}

libpq! {
    flush = "PQflush": fn(Conn) -> c_int;
    consume_input = "PQconsumeInput": fn(Conn) -> c_int;
    is_busy = "PQisBusy": fn(Conn) -> c_int;
    get_result = "PQgetResult": fn(Conn) -> Res;
    client_encoding = "PQclientEncoding": fn(Conn) -> c_int;
    socket = "PQsocket": fn(Conn) -> c_int;
    error_message = "PQerrorMessage": fn(Conn) -> *const c_char;
    result_status = "PQresultStatus": fn(Res) -> c_int;
    cmd_tuples = "PQcmdTuples": fn(Res) -> *const c_char;
    ntuples = "PQntuples": fn(Res) -> c_int;
    nfields = "PQnfields": fn(Res) -> c_int;
    ftype = "PQftype": fn(Res, c_int) -> u32;
    getvalue = "PQgetvalue": fn(Res, c_int, c_int) -> *const c_char;
    getlength = "PQgetlength": fn(Res, c_int, c_int) -> c_int;
    getisnull = "PQgetisnull": fn(Res, c_int, c_int) -> c_int;
    unescape_bytea = "PQunescapeBytea": fn(*const u8, *mut usize) -> *mut u8;
    freemem = "PQfreemem": fn(*mut c_void) -> ();
    result_error_field = "PQresultErrorField": fn(Res, c_int) -> *const c_char;
    result_error_message = "PQresultErrorMessage": fn(Res) -> *const c_char;
    clear = "PQclear": fn(Res) -> ();
    get_cancel = "PQgetCancel": fn(Conn) -> *mut c_void;
    cancel = "PQcancel": fn(*mut c_void, *mut c_char, c_int) -> c_int;
    free_cancel = "PQfreeCancel": fn(*mut c_void) -> ();
    enter_pipeline_mode = "PQenterPipelineMode": fn(Conn) -> c_int;
    send_query_params = "PQsendQueryParams": fn(Conn, *const c_char, c_int, *const u32, *const *const c_char, *const c_int, *const c_int, c_int) -> c_int;
    send_prepare = "PQsendPrepare": fn(Conn, *const c_char, *const c_char, c_int, *const u32) -> c_int;
    send_prepared = "PQsendQueryPrepared": fn(Conn, *const c_char, c_int, *const *const c_char, *const c_int, *const c_int, c_int) -> c_int;
    pipeline_sync = "PQpipelineSync": fn(Conn) -> c_int;
}

fn address(addresses: &Bound<'_, PyDict>, name: &str) -> PyResult<usize> {
    let missing = || PyValueError::new_err(format!("libpq function {name} has no address"));
    let address: usize = addresses.get_item(name)?.ok_or_else(missing)?.extract()?;
    if address == 0 {
        return Err(missing());
    }
    Ok(address)
}

/// The address of a connection or of a result.
#[derive(Clone, Copy)]
struct Pointer(usize);

/// The result to deliver at a pipeline sync point. A prepare or eviction
/// can share that point with a query. Keep the first error or the final
/// success and free each superseded result immediately.
struct PgResult {
    ptr: Pointer,
    status: c_int,
    clear: unsafe extern "C" fn(Res),
}

impl PgResult {
    fn success(&self) -> bool {
        matches!(
            self.status,
            PGRES_EMPTY_QUERY | PGRES_COMMAND_OK | PGRES_TUPLES_OK
        )
    }
}

impl Drop for PgResult {
    fn drop(&mut self) {
        // SAFETY: PQgetResult gave us this result. It stays valid after
        // the connection closes. Only this owner calls PQclear on it.
        unsafe { (self.clear)(self.ptr.0 as Res) };
    }
}

/// Why a query has no results.
enum Failure {
    /// `close` ran. Nothing waits for this query.
    Closed,
    /// The connection ended while it was idle. The server did not get the statement.
    Stale(String),
    Connection(String),
}

struct Link {
    /// The watch of a duplicate of the socket. None after `close`.
    watcher: Option<Arc<AsyncFd<OwnedFd>>>,
    /// The task that drives the connection.
    task: Option<tokio::task::AbortHandle>,
}

/// psycopg's loader tables, original text table and permission to split
/// mixed batches. Registering a text loader replaces the original table.
type LoaderGuard = (Py<PyList>, Py<PyDict>, bool);

struct Shared {
    /// Types for which this cursor has psycopg's unmodified text loaders.
    native_oids: Vec<u32>,
    loader_guard: Option<LoaderGuard>,
    /// The original loader configuration can no longer be used.
    refresh_loaders: AtomicBool,
    api: Api,
    conn: Pointer,
    link: Mutex<Link>,
    /// The time at which the first statement in flight became the first, or 0 with no statement in flight.
    head_since: AtomicU64,
    runtime: Handle,
    /// WorkerLoop.call_soon or asyncio's call_soon_threadsafe.
    call_soon: Py<PyAny>,
    /// Native FIFO of a Bolt worker. Other loops keep their own scheduler.
    worker: Option<Py<bolt_loop::WorkerLoopScheduler>>,
    /// `deliver(token, result)`, which runs on the event loop.
    deliver: Py<PyAny>,
    /// The psycopg connection. It frees the libpq connection when Python
    /// frees it, so it lives as long as a task can use the connection.
    _owner: Py<PyAny>,
}

impl Shared {
    /// Call libpq with the connection. No step starts after `close`.
    fn step<T>(&self, step: impl FnOnce(&Api, Conn) -> Result<T, Failure>) -> Result<T, Failure> {
        let link = self.link.lock().unwrap();
        if link.watcher.is_none() {
            return Err(Failure::Closed);
        }
        step(&self.api, self.conn.0 as Conn)
    }
}

fn connection_failure(api: &Api, conn: Conn, action: &str) -> Failure {
    // SAFETY: `conn` is a live connection. The message is a C string of libpq.
    let message = unsafe {
        let message = (api.error_message)(conn);
        if message.is_null() {
            String::new()
        } else {
            CStr::from_ptr(message).to_string_lossy().trim().to_owned()
        }
    };
    Failure::Connection(format!("{action} failed: {message}"))
}

fn watch_failure(error: std::io::Error) -> Failure {
    Failure::Connection(format!("the watch of the database socket failed: {error}"))
}

/// The events of `events` that the socket has now.
///
/// The reactor reports an event one time, and tokio keeps it until a caller
/// clears it. libpq does the reads and the writes, so this module cannot see
/// which call found the socket empty. It asks the kernel.
fn socket_events(fd: RawFd, events: libc::c_short) -> libc::c_short {
    let mut pollfd = libc::pollfd {
        fd,
        events,
        revents: 0,
    };
    // SAFETY: `pollfd` is a valid, exclusively borrowed array of one entry.
    let count = unsafe { libc::poll(&mut pollfd, 1, 0) };
    if count < 0 {
        // An error such as EINTR. A call that finds no data is harmless, and a lost event is not.
        return events;
    }
    pollfd.revents
}

/// A statement and the token that Python gets back with its result.
type Statement = (Query, Py<PyAny>);

struct Query {
    sql: CString,
    binding: Option<Box<Binding>>,
}

/// The queue owns the buffers until libpq copies them during send. No pointers
/// into Python or borrowed buffers cross the task boundary.
struct Binding {
    types: Vec<u32>,
    formats: Vec<c_int>,
    values: Vec<u8>,
    offsets: Vec<usize>,
    lengths: Vec<c_int>,
    name: Option<CString>,
    prepare: bool,
    evict: Option<CString>,
}

impl Query {
    /// SAFETY: the caller holds the connection lock and conn is live in pipeline mode.
    unsafe fn send(&self, api: &Api, conn: Conn) -> bool {
        use std::ptr::null;
        let plain = |sql: &CStr| {
            // SAFETY: sql is terminated, and a statement with no parameters needs no arrays.
            unsafe {
                (api.send_query_params)(conn, sql.as_ptr(), 0, null(), null(), null(), null(), 0)
                    != 0
            }
        };
        let Some(b) = &self.binding else {
            return plain(&self.sql);
        };
        if let Some(sql) = &b.evict
            && !plain(sql)
        {
            return false;
        }
        let n = b.types.len() as c_int;
        let values: Vec<*const c_char> = b
            .offsets
            .iter()
            .map(|&offset| {
                b.values
                    .get(offset)
                    .map_or(null(), |v| std::ptr::from_ref(v).cast())
            })
            .collect();
        // SAFETY: query_bound checks the count, lengths, and formats, and terminates
        // each text value. All arrays and strings stay live for the duration of send.
        unsafe {
            if let Some(name) = &b.name {
                if b.prepare
                    && (api.send_prepare)(
                        conn,
                        name.as_ptr(),
                        self.sql.as_ptr(),
                        n,
                        b.types.as_ptr(),
                    ) == 0
                {
                    return false;
                }
                (api.send_prepared)(
                    conn,
                    name.as_ptr(),
                    n,
                    values.as_ptr(),
                    b.lengths.as_ptr(),
                    b.formats.as_ptr(),
                    0,
                ) != 0
            } else {
                (api.send_query_params)(
                    conn,
                    self.sql.as_ptr(),
                    n,
                    b.types.as_ptr(),
                    values.as_ptr(),
                    b.lengths.as_ptr(),
                    b.formats.as_ptr(),
                    0,
                ) != 0
            }
        }
    }
}

/// How a statement ended.
enum Outcome {
    Results(Option<PgResult>),
    /// The server did not get the statement. Another connection can send it.
    Stale(String),
    /// The connection ended after the send. The server can have run the statement.
    Failed(String),
}

/// A statement that ended: its token, its outcome and its service time.
///
/// The service time is in nanoseconds, from the send to the result. Only a
/// statement that went out on an idle connection has one. The time of a
/// statement behind another one includes the wait for that one.
type Ended = (Py<PyAny>, Outcome, Option<u64>);

fn deliver_one(py: Python<'_>, shared: &Shared, (token, outcome, service): Ended) -> PyResult<()> {
    let message =
        |kind: i32, text: &str| triple(py, kind, none(py), text.into_pyobject(py)?.into_any());
    let result = match &outcome {
        Outcome::Results(results) => {
            let oids: &[u32] = if shared.refresh_loaders.load(Ordering::Relaxed) {
                &[]
            } else {
                &shared.native_oids
            };
            let mixed = shared
                .loader_guard
                .as_ref()
                .is_some_and(|(_, _, mixed)| *mixed);
            payload(py, &shared.api, results.as_ref(), oids, mixed)
        }
        Outcome::Stale(text) => message(STALE, text),
        Outcome::Failed(text) => message(CONNECTION_ERROR, text),
    }?;
    drop(outcome);
    let seconds = service.map(|nanoseconds| nanoseconds as f64 / 1e9);
    if shared.worker.is_some() {
        shared.deliver.call1(py, (token, result, seconds))?;
    } else {
        shared
            .call_soon
            .call1(py, (&shared.deliver, token, result, seconds))?;
    }
    Ok(())
}

/// Give each ended statement to the event loop as
/// `deliver(token, result, seconds)`: see `payload`.
fn deliver(shared: &Arc<Shared>, done: &mut Vec<Ended>) {
    if done.is_empty() {
        return;
    }
    if let Some(worker) = &shared.worker {
        // The connection lock is released. Each PGresult has its own lifetime,
        // even if cancellation or close wins the race with this callback.
        for ended in done.drain(..) {
            let shared = Arc::clone(shared);
            worker
                .get()
                .complete(move |py| deliver_one(py, &shared, ended));
        }
        return;
    }
    // A standalone reactor can finish a statement during Python shutdown.
    Python::try_attach(|py| {
        for ended in done.drain(..) {
            if let Err(error) = deliver_one(py, shared, ended) {
                error.print(py);
            }
        }
    });
}

/// Take the first statement in flight, which has all its results.
fn end_first(
    shared: &Shared,
    in_flight: &mut VecDeque<(Py<PyAny>, u64)>,
    results: Option<PgResult>,
) -> Ended {
    let (token, sent) = in_flight.pop_front().expect("a statement is in flight");
    let now = clock();
    // The server starts the next statement now.
    let head = if in_flight.is_empty() { 0 } else { now };
    shared.head_since.store(head, Ordering::Relaxed);
    let service = (sent != 0).then(|| now.saturating_sub(sent));
    (token, Outcome::Results(results), service)
}

/// Drive one connection: send each statement of `queue`, and read the results in their order.
async fn drive(
    shared: Arc<Shared>,
    watcher: Arc<AsyncFd<OwnedFd>>,
    mut queue: tokio::sync::mpsc::UnboundedReceiver<Statement>,
    initial_encoding: c_int,
) {
    let fd = watcher.get_ref().as_raw_fd();
    // The statements that libpq did not get yet.
    let mut waiting: VecDeque<Statement> = VecDeque::new();
    // Each statement that libpq got, in the order of the results: its token,
    // and the time of its send when the connection was idle then, else 0.
    let mut in_flight: VecDeque<(Py<PyAny>, u64)> = VecDeque::new();
    let mut current: Option<PgResult> = None;
    let mut done: Vec<Ended> = Vec::new();
    // True while libpq holds data that the socket did not take.
    let mut unsent = false;
    // False after Python dropped the connection object.
    let mut open = true;
    // A failure of the watch of the socket, for the next turn of the loop.
    let mut watch: Result<(), Failure> = Ok(());
    loop {
        while let Ok(statement) = queue.try_recv() {
            waiting.push_back(statement);
        }
        let step = std::mem::replace(&mut watch, Ok(())).and_then(|()| {
            shared.step(|api, conn| {
                // SAFETY: `conn` is a live connection in pipeline mode, and a step is its only user.
                unsafe {
                    if !waiting.is_empty() && in_flight.is_empty() {
                        // An idle connection has no input. Input before the
                        // statement is a message that no query asked for, and
                        // then usually the end of the connection: a server that
                        // stops sends a last message and closes a moment later.
                        if socket_events(fd, libc::POLLIN) != 0 {
                            return Err(Failure::Stale(
                                "the server sent data or closed the connection while it was idle"
                                    .to_owned(),
                            ));
                        }
                    }
                    while let Some((query, token)) = waiting.pop_front() {
                        let sent = if in_flight.is_empty() {
                            let now = clock();
                            shared.head_since.store(now, Ordering::Relaxed);
                            now
                        } else {
                            0
                        };
                        // From here, a failure is a failure of this statement. libpq
                        // sends a large statement in parts, so the server can have
                        // a statement that libpq then reports as not sent.
                        in_flight.push_back((token, sent));
                        unsent = true;
                        if !query.send(api, conn) || (api.pipeline_sync)(conn) == 0 {
                            return Err(connection_failure(api, conn, "sending query"));
                        }
                    }
                    if unsent {
                        match (api.flush)(conn) {
                            0 => unsent = false,
                            1 => {}
                            _ => return Err(connection_failure(api, conn, "sending query")),
                        }
                    }
                    if !in_flight.is_empty()
                        && socket_events(fd, libc::POLLIN) != 0
                        && (api.consume_input)(conn) == 0
                    {
                        return Err(connection_failure(api, conn, "consuming input"));
                    }
                    // PQgetResult gives a null result after the results of each
                    // statement. The count stops a loop on null results.
                    let mut ends = 0;
                    while !in_flight.is_empty() && ends < 3 && (api.is_busy)(conn) == 0 {
                        let result = (api.get_result)(conn);
                        if result.is_null() {
                            ends += 1;
                            continue;
                        }
                        ends = 0;
                        let status = (api.result_status)(result);
                        if status == PGRES_PIPELINE_SYNC {
                            // A statement can change client_encoding, even inside a transaction.
                            // Check the session before handing its next result to the decoder.
                            if (api.client_encoding)(conn) != initial_encoding {
                                shared.refresh_loaders.store(true, Ordering::Relaxed);
                            }
                            // The sync point of the first statement: its results are complete.
                            (api.clear)(result);
                            done.push(end_first(&shared, &mut in_flight, current.take()));
                            continue;
                        }
                        let item = PgResult {
                            ptr: Pointer(result as usize),
                            status,
                            clear: api.clear,
                        };
                        if current.as_ref().is_none_or(PgResult::success) {
                            current = Some(item);
                        }
                        if matches!(status, PGRES_COPY_OUT | PGRES_COPY_IN | PGRES_COPY_BOTH) {
                            // The connection stays in the copy. Python reports
                            // the statement, and the connection ends here.
                            done.push(end_first(&shared, &mut in_flight, current.take()));
                            return Err(Failure::Connection(
                                "the connection is in a COPY".to_owned(),
                            ));
                        }
                    }
                }
                Ok(())
            })
        });
        match step {
            Ok(()) => {}
            // `close` ran. Nothing waits for these statements.
            Err(Failure::Closed) => return,
            Err(failure) => {
                let (stale, text) = match failure {
                    Failure::Stale(text) => (true, text),
                    Failure::Connection(text) => (false, text),
                    Failure::Closed => unreachable!("handled above"),
                };
                for (token, _sent) in in_flight.drain(..) {
                    done.push((token, Outcome::Failed(text.clone()), None));
                }
                // No statement comes after this point, and the server got none of these.
                queue.close();
                while let Ok(statement) = queue.try_recv() {
                    waiting.push_back(statement);
                }
                let reason = if stale {
                    text
                } else {
                    format!("the connection ended: {text}")
                };
                for (_sql, token) in waiting.drain(..) {
                    done.push((token, Outcome::Stale(reason.clone()), None));
                }
                deliver(&shared, &mut done);
                return;
            }
        }
        deliver(&shared, &mut done);
        if !open && in_flight.is_empty() && waiting.is_empty() {
            return;
        }
        // tokio keeps an event until a caller clears it. libpq does the reads
        // and the writes, so the kernel tells if the event is still true.
        let clear = |guard: std::io::Result<tokio::io::unix::AsyncFdReadyGuard<'_, OwnedFd>>,
                     events: libc::c_short| {
            guard.map_err(watch_failure).map(|mut guard| {
                if socket_events(fd, events) == 0 {
                    guard.clear_ready();
                }
            })
        };
        watch = tokio::select! {
            biased;
            statement = queue.recv(), if open => {
                match statement {
                    Some(statement) => waiting.push_back(statement),
                    None => open = false,
                }
                Ok(())
            }
            guard = watcher.readable(), if !in_flight.is_empty() => clear(guard, libc::POLLIN),
            guard = watcher.writable(), if unsent => clear(guard, libc::POLLOUT),
        };
    }
}

fn triple<'py>(
    py: Python<'py>,
    kind: i32,
    first: Bound<'py, PyAny>,
    second: Bound<'py, PyAny>,
) -> PyResult<Py<PyAny>> {
    let kind = kind.into_pyobject(py)?.into_any();
    Ok(PyTuple::new(py, [kind, first, second])?.into_any().unbind())
}

fn none(py: Python<'_>) -> Bound<'_, PyAny> {
    py.None().into_bound(py)
}

/// PostgreSQL built-in text formats only. The connection supplies the subset
/// eligible for direct conversion, including the encoding check for strings.
fn decode<'py>(py: Python<'py>, oid: u32, bytes: &[u8]) -> Option<Bound<'py, PyAny>> {
    Some(match oid {
        16 if matches!(bytes, b"t" | b"f") => PyBool::new(py, bytes == b"t").to_owned().into_any(),
        20 | 21 | 23 | 26 => {
            PyInt::new(py, std::str::from_utf8(bytes).ok()?.parse::<i64>().ok()?).into_any()
        }
        700 | 701 => {
            PyFloat::new(py, std::str::from_utf8(bytes).ok()?.parse::<f64>().ok()?).into_any()
        }
        // Check UTF-8 once, when Python builds the string. Django registers
        // the same text loader for cidr, inet and jsonb as for text.
        18 | 19 | 25 | 650 | 869 | 1042 | 1043 | 3802 => {
            PyString::from_bytes(py, bytes).ok()?.into_any()
        }
        _ => return None,
    })
}

/// A batch with both native values and bytes for psycopg. Keep it flat
/// until the request task can run the loaders and build the final tuples.
#[pyclass]
struct MixedRows {
    width: usize,
    raw: Vec<usize>,
    cells: Vec<Py<PyAny>>,
}

#[pymethods]
impl MixedRows {
    fn __len__(&self) -> usize {
        self.cells.len() / self.width
    }

    fn load_rows<'py>(
        &mut self,
        py: Python<'py>,
        load: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyList>> {
        let rows = PyList::empty(py);
        let mut cells = std::mem::take(&mut self.cells).into_iter();
        while !cells.as_slice().is_empty() {
            let raw = PyTuple::new(py, self.raw.iter().map(|&i| &cells.as_slice()[i]))?;
            let loaded = load.call1((raw,))?.cast_into::<PyTuple>()?;
            if loaded.len() != self.raw.len() {
                return Err(PyValueError::new_err(
                    "unexpected number of columns from psycopg",
                ));
            }
            for (&i, value) in self.raw.iter().zip(loaded.iter()) {
                cells.as_mut_slice()[i] = value.unbind();
            }
            rows.append(PyTuple::new(py, cells.by_ref().take(self.width))?)?;
        }
        Ok(rows)
    }
}

/// The result of a query for Python:
///
/// - `(ROWS, oids, rows)`: the type of each column, and each row as a tuple
///   of `bytes` or `None`.
/// - `(ROWS, oids, MixedRows)`: only the columns for psycopg have OIDs.
/// - `(ROWS, None, rows)`: fully decoded native rows.
/// - `(NO_ROWS, status, count)`: command status and affected rows, if known.
/// - `(SERVER_ERROR, fields, message)`: the error fields as `{code: bytes}`,
///   and the error message of libpq as `bytes`.
fn payload(
    py: Python<'_>,
    api: &Api,
    results: Option<&PgResult>,
    native_oids: &[u32],
    mixed: bool,
) -> PyResult<Py<PyAny>> {
    let Some(chosen) = results else {
        let message = "the query gave no result".into_pyobject(py)?.into_any();
        return triple(py, CONNECTION_ERROR, none(py), message);
    };
    // SAFETY: chosen owns this live result. Each index is in its range.
    unsafe {
        let result = chosen.ptr.0 as Res;
        match chosen.status {
            PGRES_TUPLES_OK => {
                let columns = (api.nfields)(result) as usize;
                // Keep short projections on the stack. Wider rows have
                // the same decoder and use one buffer for the batch.
                let mut inline = [0; 16];
                let mut wide;
                let oids = if columns <= inline.len() {
                    &mut inline[..columns]
                } else {
                    wide = vec![0; columns];
                    &mut wide[..]
                };
                let mut native = !native_oids.is_empty();
                for (col, oid) in oids.iter_mut().enumerate() {
                    *oid = (api.ftype)(result, col as c_int);
                    native = native && native_oids.contains(oid);
                }
                let count = (api.ntuples)(result);
                let read = |row: c_int, column: c_int, oid: u32, native: bool| {
                    if (api.getisnull)(result, row, column) != 0 {
                        return Some(none(py));
                    }
                    let start = (api.getvalue)(result, row, column) as *const u8;
                    if native && oid == 17 {
                        // PQgetvalue gives a terminated text field. Use psycopg's
                        // libpq to read both the hex and escape forms of bytea.
                        let mut length = 0;
                        let data = (api.unescape_bytea)(start, &mut length);
                        if data.is_null() {
                            return None;
                        }
                        let value = PyBytes::new(py, std::slice::from_raw_parts(data, length));
                        (api.freemem)(data.cast());
                        return Some(value.into_any());
                    }
                    let length = (api.getlength)(result, row, column) as usize;
                    let bytes = std::slice::from_raw_parts(start, length);
                    if native {
                        decode(py, oid, bytes)
                    } else {
                        Some(PyBytes::new(py, bytes).into_any())
                    }
                };

                // Splitting a batch costs a tuple per row. Keep small batches
                // and results with mostly raw columns on the psycopg path.
                const MIN_NATIVE_COLUMNS: usize = 4;
                if mixed
                    && !native
                    && !native_oids.is_empty()
                    && count >= 8
                    && columns > MIN_NATIVE_COLUMNS
                {
                    let raw: Vec<_> = oids
                        .iter()
                        .enumerate()
                        .filter_map(|(i, oid)| (!native_oids.contains(oid)).then_some(i))
                        .collect();
                    let typed = columns - raw.len();
                    if typed >= MIN_NATIVE_COLUMNS && typed > raw.len() {
                        let types = PyTuple::new(py, raw.iter().map(|&i| oids[i]))?;
                        for &i in &raw {
                            // InvalidOid marks each column that still needs its loader.
                            oids[i] = 0;
                        }
                        let mut cells = Vec::new();
                        cells
                            .try_reserve_exact(columns.saturating_mul(count as usize))
                            .map_err(|_| {
                                PyMemoryError::new_err("cannot allocate PostgreSQL result")
                            })?;
                        for row in 0..count {
                            for (column, &oid) in oids.iter().enumerate() {
                                let Some(value) = read(row, column as c_int, oid, oid != 0) else {
                                    drop(cells);
                                    return payload(py, api, results, &[], false);
                                };
                                cells.push(value.unbind());
                            }
                        }
                        let rows = Bound::new(
                            py,
                            MixedRows {
                                width: columns,
                                raw,
                                cells,
                            },
                        )?;
                        return triple(py, ROWS, types.into_any(), rows.into_any());
                    }
                }

                // libpq gives the exact length. Fill the new list once, without
                // reallocating it as rows arrive. No Python code sees a partial list.
                let rows = Bound::from_owned_ptr_or_err(py, pyo3::ffi::PyList_New(count as isize))?;
                for row in 0..count {
                    let mut invalid = false;
                    let values = oids.iter().enumerate().map(|(column, &oid)| {
                        read(row, column as c_int, oid, native).unwrap_or_else(|| {
                            invalid = true;
                            none(py)
                        })
                    });
                    let tuple = PyTuple::new(py, values)?;
                    if invalid {
                        // Preserve psycopg's errors on unexpected input.
                        drop(rows);
                        return payload(py, api, results, &[], false);
                    }
                    // SAFETY: row is in bounds. SetItem takes this owned reference
                    // even on error. Each slot is set once before we return the list.
                    if pyo3::ffi::PyList_SetItem(rows.as_ptr(), row as isize, tuple.into_ptr()) < 0
                    {
                        return Err(PyErr::fetch(py));
                    }
                }
                let types = if native {
                    none(py)
                } else {
                    PyTuple::new(py, oids.iter().copied())?.into_any()
                };
                triple(py, ROWS, types, rows)
            }
            PGRES_COMMAND_OK => {
                // Read the command tag before clearing this PGresult. This
                // avoids RETURNING or an extra round trip for UPDATE counts.
                let tag = (api.cmd_tuples)(result);
                let count = if tag.is_null() {
                    None
                } else {
                    CStr::from_ptr(tag)
                        .to_str()
                        .ok()
                        .and_then(|s| s.parse::<u64>().ok())
                };
                triple(
                    py,
                    NO_ROWS,
                    PGRES_COMMAND_OK.into_pyobject(py)?.into_any(),
                    count.into_pyobject(py)?.into_any(),
                )
            }
            PGRES_FATAL_ERROR => {
                let fields = PyDict::new(py);
                for code in ERROR_FIELDS {
                    let value = (api.result_error_field)(result, c_int::from(*code));
                    if !value.is_null() {
                        fields
                            .set_item(*code, PyBytes::new(py, CStr::from_ptr(value).to_bytes()))?;
                    }
                }
                let message = (api.result_error_message)(result);
                let message = if message.is_null() {
                    PyBytes::new(py, b"")
                } else {
                    PyBytes::new(py, CStr::from_ptr(message).to_bytes())
                };
                triple(py, SERVER_ERROR, fields.into_any(), message.into_any())
            }
            status => triple(py, NO_ROWS, status.into_pyobject(py)?.into_any(), none(py)),
        }
    }
}

/// A libpq connection of psycopg, with its queries sent from Rust.
#[pyclass(frozen)]
pub struct LibpqConnection {
    shared: Arc<Shared>,
    /// The statements for `drive`.
    queue: tokio::sync::mpsc::UnboundedSender<Statement>,
}

impl LibpqConnection {
    fn enqueue(&self, sql: impl Into<Vec<u8>>, token: Bound<'_, PyAny>) -> PyResult<bool> {
        let sql = CString::new(sql)
            .map_err(|_| PyValueError::new_err("a query cannot have a NUL character"))?;
        self.submit(Query { sql, binding: None }, token)
    }

    fn submit(&self, query: Query, token: Bound<'_, PyAny>) -> PyResult<bool> {
        // A dumper can install a loader. Preserve this statement's adapters
        // before the next statement in this pipeline gets to change them.
        let py = token.py();
        if let Some((tables, original, _)) = &self.shared.loader_guard
            && !tables
                .bind(py)
                .get_item(0)
                .is_ok_and(|text| text.is(original.bind(py)))
        {
            self.shared.refresh_loaders.store(true, Ordering::Relaxed);
            token.call_method0(pyo3::intern!(py, "_capture_loaders"))?;
        }
        Ok(self.queue.send((query, token.unbind())).is_ok())
    }
}

#[pymethods]
impl LibpqConnection {
    /// The names of the libpq functions that `addresses` must have.
    #[classattr]
    #[pyo3(name = "FUNCTIONS")]
    fn functions() -> Vec<&'static str> {
        FUNCTIONS.to_vec()
    }

    #[classattr]
    #[pyo3(name = "ROWS")]
    fn rows() -> i32 {
        ROWS
    }

    #[classattr]
    #[pyo3(name = "NO_ROWS")]
    fn no_rows() -> i32 {
        NO_ROWS
    }

    #[classattr]
    #[pyo3(name = "SERVER_ERROR")]
    fn server_error() -> i32 {
        SERVER_ERROR
    }

    #[classattr]
    #[pyo3(name = "CONNECTION_ERROR")]
    fn connection_error() -> i32 {
        CONNECTION_ERROR
    }

    #[classattr]
    #[pyo3(name = "STALE")]
    fn stale() -> i32 {
        STALE
    }

    #[classattr]
    #[pyo3(name = "CANCEL_SENT")]
    fn cancel_sent() -> i32 {
        CANCEL_SENT
    }

    /// `addresses` maps the name of each libpq function to its address, in
    /// the libpq that holds the connection. `connection` is the address of
    /// the `PGconn`, and `socket` is its socket. `owner` keeps the connection
    /// open. A worker receives native completions in its ready queue.
    /// Other loops use `call_soon(deliver, token, result, seconds)`.
    ///
    /// A standalone Python event loop passes its thread-safe scheduler and
    /// requests the process reactor. Bolt workers use their current runtime.
    #[new]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (addresses, connection, socket, owner, call_soon, deliver, native_oids, standalone=false, worker=None, loader_guard=None))]
    fn new(
        addresses: &Bound<'_, PyDict>,
        connection: usize,
        socket: RawFd,
        owner: Py<PyAny>,
        call_soon: Py<PyAny>,
        deliver: Py<PyAny>,
        native_oids: Vec<u32>,
        standalone: bool,
        worker: Option<Py<bolt_loop::WorkerLoopScheduler>>,
        loader_guard: Option<LoaderGuard>,
    ) -> PyResult<Self> {
        if connection == 0 {
            return Err(PyValueError::new_err("the connection has no address"));
        }
        let api = Api::from_addresses(addresses)?;
        // SAFETY: `connection` is the address of a live connection. A libpq
        // other than the one of the connection gives a different socket here.
        if unsafe { (api.socket)(connection as Conn) } != socket {
            return Err(PyValueError::new_err(
                "the libpq functions are not those of the connection",
            ));
        }
        let runtime = connection_runtime(standalone)?;
        // SAFETY: libpq keeps the socket open while the connection is open.
        let duplicate = unsafe { BorrowedFd::borrow_raw(socket) }
            .try_clone_to_owned()
            .map_err(PyErr::from)?;
        let watcher = {
            let _guard = runtime.enter();
            // SAFETY: `duplicate` is our own duplicate of the socket. The
            // AsyncFd owns it, so it stays open and keeps its number until
            // the AsyncFd drops.
            unsafe {
                AsyncFd::register_with_interest(duplicate, Interest::READABLE | Interest::WRITABLE)
            }
            .map_err(|error| PyErr::from(std::io::Error::from(error)))?
        };
        // SAFETY: `connection` is a live, idle connection, and no task uses it yet.
        if unsafe { (api.enter_pipeline_mode)(connection as Conn) } != 1 {
            return Err(PyRuntimeError::new_err(
                "the connection did not enter the pipeline mode",
            ));
        }
        // SAFETY: the reactor has not started and the caller still owns the connection.
        let initial_encoding = unsafe { (api.client_encoding)(connection as Conn) };
        let watcher = Arc::new(watcher);
        let shared = Arc::new(Shared {
            native_oids,
            refresh_loaders: AtomicBool::new(loader_guard.is_none()),
            loader_guard,
            api,
            conn: Pointer(connection),
            link: Mutex::new(Link {
                watcher: Some(Arc::clone(&watcher)),
                task: None,
            }),
            head_since: AtomicU64::new(0),
            runtime,
            call_soon,
            worker,
            deliver,
            _owner: owner,
        });
        let (queue, statements) = tokio::sync::mpsc::unbounded_channel();
        let task = shared.runtime.spawn(drive(
            Arc::clone(&shared),
            watcher,
            statements,
            initial_encoding,
        ));
        shared.link.lock().unwrap().task = Some(task.abort_handle());
        Ok(Self { shared, queue })
    }

    #[getter]
    fn refresh_loaders(&self) -> bool {
        self.shared.refresh_loaders.load(Ordering::Relaxed)
    }

    /// Send `sql` after the statements that are in flight. Returns false
    /// when the connection ended: the server does not get the statement.
    ///
    /// The event loop gets `deliver(token, result, seconds)` when the
    /// statement ends: see `payload` and `Ended`. A connection that ended after the send gives
    /// `(CONNECTION_ERROR, None, message)`. A connection that ended before
    /// the send gives `(STALE, None, message)`. A statement that `close`
    /// stops gives no call.
    fn query(&self, sql: &[u8], token: Bound<'_, PyAny>) -> PyResult<bool> {
        self.enqueue(sql, token)
    }

    /// Bind and queue one client-side statement. None means no adapter ran
    /// and no query was sent. False means the connection ended before send.
    fn bind_and_send(
        &self,
        cursor: &Bound<'_, PyAny>,
        transformer: &Bound<'_, PyAny>,
        sql: &Bound<'_, PyString>,
        params: &Bound<'_, PyTuple>,
        token: Bound<'_, PyAny>,
    ) -> PyResult<Option<bool>> {
        let rendered = {
            // A busy connection takes the ordinary path. It releases the GIL
            // while waiting for exclusive access to libpq.
            let Ok(_guard) = self.shared.link.try_lock() else {
                return Ok(None);
            };
            let Some(rendered) = bind::client(cursor, transformer, sql, params)? else {
                return Ok(None);
            };
            rendered
        };
        // Preserve the exact SQL for Django's query log before publishing the send.
        let py = sql.py();
        token.setattr(pyo3::intern!(py, "query"), PyBytes::new(py, &rendered))?;
        self.enqueue(rendered, token).map(Some)
    }

    /// Convert positional markers to numbered placeholders without touching the parameters.
    #[staticmethod]
    fn layout(sql: &str) -> Option<(Vec<u8>, usize)> {
        bind::server(sql)
    }

    /// Send psycopg-adapted parameters without rendering literals into the SQL.
    /// Slot zero denotes an unnamed statement. Only numeric IDs form SQL identifiers.
    fn query_bound(
        &self,
        sql: &[u8],
        token: Bound<'_, PyAny>,
        types: Vec<u32>,
        formats: Vec<c_int>,
        values: &Bound<'_, PyAny>,
        plan: (u64, bool, u64),
    ) -> PyResult<bool> {
        let (id, prepare, evict) = plan;
        // psycopg returns a list or the empty tuple. For custom containers
        // preserve PyO3's sequence checks and copy each item during iteration.
        let custom;
        let values = if values.is_exact_instance_of::<PyList>()
            || values.is_exact_instance_of::<PyTuple>()
        {
            values
        } else {
            custom = values
                .extract::<Vec<Option<Vec<u8>>>>()?
                .into_pyobject(values.py())?;
            &custom
        };
        let invalid_count = || PyValueError::new_err("invalid PostgreSQL parameter count");
        let count = types.len();
        if count > u16::MAX as usize || count != formats.len() || count != values.len()? {
            return Err(invalid_count());
        }
        // Copy the driver's buffers into one vector, including a terminator
        // for every value. Empty binary values must have an address distinct
        // from SQL NULL. Only integer offsets cross the task boundary.
        let mut bytes = Vec::with_capacity(count * 8);
        let mut lengths = Vec::with_capacity(count);
        let mut offsets = Vec::with_capacity(count);
        for (i, item) in values.try_iter()?.enumerate() {
            let value = item?;
            let format = *formats.get(i).ok_or_else(invalid_count)?;
            if !matches!(format, 0 | 1) {
                return Err(PyValueError::new_err("invalid PostgreSQL parameter format"));
            }
            if value.is_none() {
                lengths.push(0);
                // This offset is outside every buffer. get() maps it to a null pointer.
                offsets.push(usize::MAX);
                continue;
            }
            let start = bytes.len();
            if let Ok(buf) = value.cast::<PyBytes>() {
                bytes.extend_from_slice(buf.as_bytes());
            } else if let Ok(buf) = value.cast::<PyByteArray>() {
                with_critical_section(buf, || {
                    // SAFETY: the bytearray is locked and no Python API is
                    // called until after the Rust-owned copy is complete.
                    bytes.extend_from_slice(unsafe { buf.as_bytes() });
                });
            } else {
                // Custom adapters can return other sequences of unsigned bytes.
                bytes.extend_from_slice(&value.extract::<Vec<u8>>()?);
            }
            let copied = &bytes[start..];
            lengths.push(
                c_int::try_from(copied.len())
                    .map_err(|_| PyValueError::new_err("PostgreSQL parameter too large"))?,
            );
            if format == 0 && copied.contains(&0) {
                return Err(PyValueError::new_err("a text parameter cannot contain NUL"));
            }
            offsets.push(start);
            bytes.push(0);
        }
        if lengths.len() != count {
            return Err(invalid_count());
        }
        // An execution of a named statement sends only its name and parameters.
        let sql = if id != 0 && !prepare {
            CString::default()
        } else {
            CString::new(sql)
                .map_err(|_| PyValueError::new_err("a query cannot have a NUL character"))?
        };
        let binding = Binding {
            types,
            formats,
            values: bytes,
            offsets,
            lengths,
            prepare,
            name: (id != 0).then(|| CString::new(format!("_bolt_{id}")).unwrap()),
            evict: (evict != 0).then(|| CString::new(format!("DEALLOCATE _bolt_{evict}")).unwrap()),
        };
        self.submit(
            Query {
                sql,
                binding: Some(Box::new(binding)),
            },
            token,
        )
    }

    /// True when the first statement in flight is the first for more than
    /// `after` seconds, and the socket has no data. A statement behind it
    /// waits for it.
    ///
    /// The event loop and the task of the connection can share one thread.
    /// The task then does not run while the loop runs Python code, and a
    /// result waits in the socket. Such a statement is not slow.
    fn stalled(&self, after: f64) -> bool {
        let head = self.shared.head_since.load(Ordering::Relaxed);
        if head == 0 || clock().saturating_sub(head) as f64 <= after * 1e9 {
            return false;
        }
        // A task that holds the lock reads the socket now.
        let Ok(link) = self.shared.link.try_lock() else {
            return false;
        };
        link.watcher
            .as_ref()
            .is_some_and(|watcher| socket_events(watcher.get_ref().as_raw_fd(), libc::POLLIN) == 0)
    }

    /// Call `function(*arguments)` while no task calls libpq with the
    /// connection. psycopg reads the connection to escape a parameter.
    #[pyo3(signature = (function, *arguments))]
    fn exclusive(
        &self,
        py: Python<'_>,
        function: Bound<'_, PyAny>,
        arguments: Bound<'_, PyTuple>,
    ) -> PyResult<Py<PyAny>> {
        if let Ok(_link) = self.shared.link.try_lock() {
            return function.call1(arguments).map(Bound::unbind);
        }
        // A task is in libpq, and it can need the GIL: see the module text.
        let (function, arguments) = (function.unbind(), arguments.unbind());
        py.detach(|| {
            let _link = self.shared.link.lock().unwrap();
            Python::attach(|py| function.call1(py, arguments.into_bound(py)))
        })
    }

    /// Ask the server to stop the statement that it runs on this connection.
    /// The caller makes sure that only its statement is in flight. Returns
    /// false when the connection is closed or libpq gives no cancel request.
    ///
    /// The request opens a connection of its own and blocks, so a blocking
    /// thread of the runtime sends it, with no GIL. When the request ended,
    /// the event loop gets `deliver(token, (CANCEL_SENT, None, error), None)`.
    /// `error` is None, or the message of libpq.
    fn cancel(&self, py: Python<'_>, token: Py<PyAny>) -> bool {
        let shared = Arc::clone(&self.shared);
        let request = py.detach(|| {
            let link = shared.link.lock().unwrap();
            // None after `close`.
            link.watcher.as_ref()?;
            // SAFETY: the connection is live, and the lock keeps the task of the query out of libpq.
            let request = unsafe { (shared.api.get_cancel)(shared.conn.0 as Conn) };
            (!request.is_null()).then_some(Pointer(request as usize))
        });
        let Some(request) = request else {
            return false;
        };
        let runtime = shared.runtime.clone();
        runtime.spawn_blocking(move || {
            let api = shared.api;
            let mut buffer = [0 as c_char; 256];
            // SAFETY: the request came from PQgetCancel. It has its own copy
            // of the address of the server, so it stays valid when the
            // connection closes. This thread is its only user, and frees it one time.
            let error = unsafe {
                let sent = (api.cancel)(request.0 as *mut c_void, buffer.as_mut_ptr(), 256);
                (api.free_cancel)(request.0 as *mut c_void);
                (sent == 0).then(|| {
                    CStr::from_ptr(buffer.as_ptr())
                        .to_string_lossy()
                        .trim()
                        .to_owned()
                })
            };
            Python::try_attach(move |py| {
                let delivered = error
                    .into_pyobject(py)
                    .map_err(PyErr::from)
                    .and_then(|error| triple(py, CANCEL_SENT, none(py), error.into_any()))
                    .and_then(|result| {
                        shared
                            .call_soon
                            .call1(py, (&shared.deliver, token, result, py.None()))
                    });
                if let Err(error) = delivered {
                    error.print(py);
                }
            });
        });
        true
    }

    /// Stop the query in flight and the watch of the socket. After this call
    /// returns, this object makes no call into libpq, and the caller can
    /// close the connection.
    fn close(&self, py: Python<'_>) {
        let task = py.detach(|| {
            let mut link = self.shared.link.lock().unwrap();
            link.watcher = None;
            link.task.take()
        });
        if let Some(task) = task {
            task.abort();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn standalone_reactor_is_shared_only_within_one_process() {
        let slot = OnceBox::new();
        let first = Reactor::for_process(&slot, 1).unwrap();
        let second = std::thread::scope(|scope| {
            scope
                .spawn(|| Reactor::for_process(&slot, 1).unwrap())
                .join()
                .unwrap()
        });
        assert_eq!(first.id(), second.id());

        // Simulate a PID change without forking a multithreaded test runner.
        let child = Reactor::for_process(&slot, 2).unwrap();
        assert_ne!(first.id(), child.id());
        assert_eq!(child.id(), Reactor::for_process(&slot, 2).unwrap().id());
        let (send, recv) = std::sync::mpsc::channel();
        child.spawn(async move { send.send(42).unwrap() });
        assert_eq!(
            recv.recv_timeout(std::time::Duration::from_secs(5))
                .unwrap(),
            42
        );
    }

    #[test]
    fn worker_uses_its_existing_runtime() {
        let worker = Builder::new_current_thread().build().unwrap();
        let _guard = worker.enter();
        assert_eq!(
            connection_runtime(false).unwrap().id(),
            worker.handle().id()
        );
    }
}
