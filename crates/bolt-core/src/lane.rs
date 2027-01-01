//! Request lanes for routes with Django middleware.
//!
//! A lane is one OS thread with a pinned Python thread state. One lane serves
//! one request at a time. Thread-local state, such as a tenant database
//! connection, thus stays with its request. Lanes stay alive between
//! requests, so their database connections stay open, as with WSGI worker
//! threads.
//!
//! A single Rust scheduler owns lane capacity for the process:
//! `live_lanes + pending_spawns <= capacity()`.
//! Every lane creation path (`dispatch` and `RequestLane`) goes through one
//! bounded FIFO admission queue serviced by the pure-Rust `bolt-lane-admission`
//! coordinator. The coordinator never attaches to Python, never runs Python
//! callbacks, and never blocks in `JoinHandle::join()`.
//!
//! A lane has two uses:
//! - `dispatch` runs a complete sync request on a lane, with no asyncio.
//! - `RequestLane` gives an async request one lane for its sync work. asgiref
//!   uses it as the executor of the request's thread-sensitive context.

use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError, SendError, Sender, channel};
use std::sync::{Arc, OnceLock};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use parking_lot::{Mutex, RwLock};
use pyo3::create_exception;
use pyo3::exceptions::PyRuntimeError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyTuple};
use tokio::sync::oneshot;

create_exception!(django_bolt._core, LaneQueueFullError, PyRuntimeError);

const DEFAULT_IDLE_SECONDS: f64 = 10.0;
const MIN_DEFAULT_CAPACITY: usize = 32;
const MAX_DEFAULT_CAPACITY: usize = 256;
const MIN_DEFAULT_WAITERS: usize = 128;

/// Extra lanes the coordinator may spawn beyond `capacity()` while there are
/// waiters and no idle lane. Without this, a full pool makes the coordinator
/// stop assigning and the last waiter blocks forever when the event loop also
/// waits on it. The extra lanes are ordinary lanes: they close on the idle
/// timeout, and they are only used while work is waiting.
const OVER_CAP_LANES: usize = 2;

/// How long `shutdown` and `stop_idle_lanes` wait for busy lanes. A lane can
/// still run the last call of an async request after the response.
#[cfg(not(test))]
const STOP_WAIT: Duration = Duration::from_secs(2);
/// The unit tests of the wait run for the complete time, so it is short there.
#[cfg(test)]
const STOP_WAIT: Duration = Duration::from_millis(200);

/// Poll interval used by `admission_main` only while exited lane handles are
/// still finishing OS teardown (`!handle.is_finished()`).
const REAP_POLL: Duration = Duration::from_millis(2);

static IDLE: OnceLock<Duration> = OnceLock::new();
static CAPACITY: OnceLock<usize> = OnceLock::new();
static MAX_WAITERS: OnceLock<usize> = OnceLock::new();

#[cfg(test)]
static TEST_CAPACITY_OVERRIDE: AtomicUsize = AtomicUsize::new(0);
#[cfg(test)]
static TEST_MAX_WAITERS_OVERRIDE: AtomicUsize = AtomicUsize::new(0);
#[cfg(test)]
static TEST_SPAWN_FAIL_COUNT: AtomicUsize = AtomicUsize::new(0);
#[cfg(test)]
static TEST_OVER_CAP_LANES: AtomicUsize = AtomicUsize::new(0);

/// Structured error returned by the lane scheduler for dispatch callers.
#[derive(Debug)]
pub enum LaneError {
    /// The bounded FIFO waiter queue is full.
    QueueFull,
    /// The lane pool is shutting down or has stopped.
    Stopped,
    /// Spawning a native lane thread or the coordinator failed.
    SpawnFailed(String),
    /// A Python exception raised by the dispatched request callable.
    Python(PyErr),
}

impl From<LaneError> for PyErr {
    fn from(err: LaneError) -> Self {
        match err {
            LaneError::QueueFull => LaneQueueFullError::new_err("request lane queue is full"),
            LaneError::Stopped => PyRuntimeError::new_err("request lanes stopped"),
            LaneError::SpawnFailed(message) => {
                PyRuntimeError::new_err(format!("could not start a request lane: {message}"))
            }
            LaneError::Python(py_err) => py_err,
        }
    }
}

/// The idle time after which a lane stops. `DJANGO_BOLT_LANE_IDLE_SECONDS` sets
/// it at startup (see `configure_idle_time`).
fn idle_time() -> Duration {
    *IDLE.get_or_init(|| Duration::from_secs_f64(DEFAULT_IDLE_SECONDS))
}

fn default_capacity() -> usize {
    std::thread::available_parallelism()
        .map_or(8, usize::from)
        .saturating_mul(4)
        .clamp(MIN_DEFAULT_CAPACITY, MAX_DEFAULT_CAPACITY)
}

fn default_max_waiters(capacity: usize) -> usize {
    capacity.saturating_mul(4).max(MIN_DEFAULT_WAITERS)
}

fn capacity() -> usize {
    #[cfg(test)]
    {
        let override_value = TEST_CAPACITY_OVERRIDE.load(Ordering::Relaxed);
        if override_value > 0 {
            return override_value;
        }
    }
    *CAPACITY.get_or_init(|| {
        std::env::var("DJANGO_BOLT_MAX_LANES")
            .ok()
            .and_then(|raw| {
                parse_positive_usize("DJANGO_BOLT_MAX_LANES", Some(&raw))
                    .ok()
                    .flatten()
            })
            .unwrap_or_else(default_capacity)
    })
}

fn max_waiters() -> usize {
    #[cfg(test)]
    {
        let override_value = TEST_MAX_WAITERS_OVERRIDE.load(Ordering::Relaxed);
        if override_value > 0 {
            return override_value;
        }
    }
    *MAX_WAITERS.get_or_init(|| {
        std::env::var("DJANGO_BOLT_MAX_LANE_WAITERS")
            .ok()
            .and_then(|raw| {
                parse_positive_usize("DJANGO_BOLT_MAX_LANE_WAITERS", Some(&raw))
                    .ok()
                    .flatten()
            })
            .unwrap_or_else(|| default_max_waiters(capacity()))
    })
}

fn parse_positive_usize(name: &str, raw: Option<&str>) -> Result<Option<usize>, String> {
    crate::settings::parse_env(name, raw, "an integer more than 0", |n: &usize| *n > 0)
}

/// Read `DJANGO_BOLT_LANE_IDLE_SECONDS`, `DJANGO_BOLT_MAX_LANES`, and
/// `DJANGO_BOLT_MAX_LANE_WAITERS` once at startup, and start the lane
/// coordinator threads so event-loop callers do not spawn them synchronously.
/// An invalid value raises `ImproperlyConfigured`.
pub fn configure_idle_time(py: Python<'_>) -> PyResult<()> {
    let raw =
        crate::settings::read_env(py, "DJANGO_BOLT_LANE_IDLE_SECONDS", "a number more than 0")?;
    let idle = parse_idle_time(raw.as_deref())
        .map_err(|message| crate::settings::improperly_configured(py, message))?;
    let _ = IDLE.set(idle);

    let raw = crate::settings::read_env(py, "DJANGO_BOLT_MAX_LANES", "an integer more than 0")?;
    let limit = parse_positive_usize("DJANGO_BOLT_MAX_LANES", raw.as_deref())
        .map_err(|message| crate::settings::improperly_configured(py, message))?;
    let resolved_capacity = *CAPACITY.get_or_init(|| limit.unwrap_or_else(default_capacity));

    let raw =
        crate::settings::read_env(py, "DJANGO_BOLT_MAX_LANE_WAITERS", "an integer more than 0")?;
    let waiter_limit = parse_positive_usize("DJANGO_BOLT_MAX_LANE_WAITERS", raw.as_deref())
        .map_err(|message| crate::settings::improperly_configured(py, message))?;
    let _ = MAX_WAITERS
        .get_or_init(|| waiter_limit.unwrap_or_else(|| default_max_waiters(resolved_capacity)));

    // Start coordinator and failure-delivery workers eagerly outside the event loop.
    // Transient spawn errors are not cached permanently and are retried on demand.
    if let Err(err) = ensure_fail_worker() {
        log::warn!("request lane failure worker did not start eagerly: {err}");
    }
    if let Err(err) = ensure_coordinator() {
        log::warn!("request lane coordinator did not start eagerly: {err}");
    }
    Ok(())
}

fn parse_idle_time(raw: Option<&str>) -> Result<Duration, String> {
    let seconds = crate::settings::parse_env(
        "DJANGO_BOLT_LANE_IDLE_SECONDS",
        raw,
        "a number more than 0",
        |seconds: &f64| *seconds > 0.0 && Duration::try_from_secs_f64(*seconds).is_ok(),
    )?;
    Ok(Duration::from_secs_f64(
        seconds.unwrap_or(DEFAULT_IDLE_SECONDS),
    ))
}

enum Job {
    /// A complete sync request. The lane is idle again after it. The server
    /// awaits the result on its Tokio runtime.
    Request {
        callable: Py<PyAny>,
        request: Py<PyAny>,
        done: oneshot::Sender<Result<Py<PyAny>, LaneError>>,
    },
    /// One sync call of an async request. The request keeps the lane until `Release`.
    Call {
        func: Py<PyAny>,
        args: Py<PyTuple>,
        kwargs: Option<Py<PyDict>>,
        future: Py<PyAny>,
    },
    /// The end of an async request. `listed` is true when `RequestLane::release`
    /// put the lane in the idle list.
    Release { listed: bool },
    /// Stop the lane. The sender, if one exists, gets a message after the
    /// lane closed its database connections.
    Stop(Option<Sender<()>>),
}

struct IdleLane {
    id: u64,
    sender: Sender<Job>,
    /// The count of sent calls that the lane did not complete yet.
    pending: Arc<AtomicUsize>,
}

struct LaneEntry {
    sender: Sender<Job>,
    /// Kept until `handle.is_finished()` is true so capacity is held until
    /// the OS thread has actually terminated.
    handle: Option<JoinHandle<()>>,
}

enum Reservation {
    Request {
        callable: Py<PyAny>,
        request: Py<PyAny>,
        done: oneshot::Sender<Result<Py<PyAny>, LaneError>>,
        cancelled: Arc<AtomicBool>,
        /// Set once the coordinator pops this request out of the wait queue and
        /// takes ownership of it. `waiting_active` is decremented at that point,
        /// so a later cancellation must not decrement it again.
        claimed: Arc<AtomicBool>,
    },
    RequestLane {
        state: Arc<Mutex<LaneState>>,
        cancelled: Arc<AtomicBool>,
        /// Shared with `LaneState::Waiting`. Set when the coordinator pops this
        /// reservation, so a cancel after the claim does not remove the count twice.
        claimed: Arc<AtomicBool>,
    },
}

impl Reservation {
    fn is_cancelled(&self) -> bool {
        match self {
            Self::Request {
                done, cancelled, ..
            } => cancelled.load(Ordering::Acquire) || done.is_closed(),
            Self::RequestLane { cancelled, .. } => cancelled.load(Ordering::Acquire),
        }
    }

    /// Mark a non-cancelled request as claimed (popped from the wait queue).
    /// The caller holds the scheduler lock, so this cannot race with a cancel.
    fn mark_claimed(&mut self) {
        match self {
            Self::Request { claimed, .. } => claimed.store(true, Ordering::Release),
            Self::RequestLane { claimed, .. } => claimed.store(true, Ordering::Release),
        }
    }
}

/// How many lanes above `capacity()` the coordinator may spawn while waiters
/// are queued and no lane is idle. Tests lower this to 0 to keep the
/// deterministic base-capacity scheduling; production uses `OVER_CAP_LANES`.
fn over_cap_limit() -> usize {
    #[cfg(test)]
    {
        TEST_OVER_CAP_LANES.load(Ordering::Relaxed)
    }
    #[cfg(not(test))]
    {
        OVER_CAP_LANES
    }
}

/// Whether the front waiter can use a bounded over-capacity lane: a sync
/// `dispatch` submission with room left in the wait queue. Async lane submits
/// and full queues keep the hard capacity and 503 bounds.
fn over_cap_waiter(guard: &SchedulerState) -> bool {
    if guard.waiting_active >= max_waiters() {
        return false;
    }
    matches!(
        guard.waiting.front(),
        Some(waiter) if matches!(waiter, Reservation::Request { .. })
    )
}

struct SchedulerState {
    /// Idle lanes, most recently used last. LIFO keeps a small hot set of lanes
    /// busy and lets the others reach the idle time. A lane in this list has no
    /// owner and no pending call. Only the `Release` of its last async request
    /// can be in flight to it, and the lane runs that `Release` before the jobs
    /// of its next owner.
    idle: Vec<IdleLane>,
    /// Every lane that is alive (idle, reserved, running, or exiting until joined).
    lanes: HashMap<u64, LaneEntry>,
    /// Spawn slots reserved before `std::thread::Builder::spawn()` finishes.
    pending_spawns: usize,
    /// Bounded FIFO queue of waiting callers.
    waiting: VecDeque<Reservation>,
    /// Count of non-cancelled entries currently tracked in `waiting`.
    waiting_active: usize,
    /// True after permanent `shutdown()`.
    stopping: bool,
    /// Read-only observability counters.
    spawned_total: u64,
    peak_live_plus_spawning: usize,
    peak_waiting: usize,
    rejected_queue_full: u64,
    wake_transfers: u64,
}

impl SchedulerState {
    fn new_with_maps() -> Self {
        Self {
            idle: Vec::new(),
            lanes: HashMap::new(),
            pending_spawns: 0,
            waiting: VecDeque::new(),
            waiting_active: 0,
            stopping: false,
            spawned_total: 0,
            peak_live_plus_spawning: 0,
            peak_waiting: 0,
            rejected_queue_full: 0,
            wake_transfers: 0,
        }
    }

    fn update_live_peak(&mut self) {
        let total = self.lanes.len() + self.pending_spawns;
        if total > self.peak_live_plus_spawning {
            self.peak_live_plus_spawning = total;
        }
    }

    fn compact_waiting_if_needed(&mut self, limit: usize) {
        if self.waiting.len() > self.waiting_active.saturating_mul(2).max(limit) {
            self.waiting.retain(|entry| !entry.is_cancelled());
        }
    }
}

static STATE: OnceLock<Mutex<SchedulerState>> = OnceLock::new();

fn state() -> &'static Mutex<SchedulerState> {
    STATE.get_or_init(|| Mutex::new(SchedulerState::new_with_maps()))
}

enum CoordinatorMsg {
    Wake,
    Exited(u64),
    Shutdown,
}

struct CoordinatorHandle {
    tx: Sender<CoordinatorMsg>,
    handle: JoinHandle<()>,
}

static COORDINATOR: Mutex<Option<CoordinatorHandle>> = Mutex::new(None);

enum FailMsg {
    Jobs { jobs: Vec<Job>, message: String },
    Shutdown,
}

struct FailWorkerHandle {
    tx: Sender<FailMsg>,
    handle: JoinHandle<()>,
}

static FAIL_WORKER: Mutex<Option<FailWorkerHandle>> = Mutex::new(None);

static NEXT_ID: AtomicU64 = AtomicU64::new(0);
/// True after `shutdown` stopped its wait for the lanes. Then Python can
/// finalize, and a lane must not attach.
static PYTHON_CLOSED: AtomicBool = AtomicBool::new(false);
/// A lane or failure worker holds the read lock while it attaches.
/// `shutdown` takes the write lock after it sets `PYTHON_CLOSED`, so it waits
/// for any thread that read the flag before.
static PYTHON_GATE: RwLock<()> = RwLock::new(());
/// `concurrent.futures.Future`, which `RequestLane.submit` creates for each call.
static FUTURE_CLASS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Ensures the pure-Rust admission coordinator is running.
/// Retries after transient spawn failures instead of caching an error forever.
fn ensure_coordinator() -> Result<Sender<CoordinatorMsg>, String> {
    let mut guard = COORDINATOR.lock();
    if let Some(existing) = guard.as_ref() {
        return Ok(existing.tx.clone());
    }
    if state().lock().stopping {
        return Err("request lanes stopped".to_owned());
    }
    let (tx, rx) = channel();
    let handle = std::thread::Builder::new()
        .name("bolt-lane-admission".into())
        .spawn(move || admission_main(rx))
        .map_err(|err| err.to_string())?;
    let sender = tx.clone();
    *guard = Some(CoordinatorHandle { tx, handle });
    Ok(sender)
}

fn notify_coordinator(msg: CoordinatorMsg) {
    let tx = COORDINATOR.lock().as_ref().map(|c| c.tx.clone());
    if let Some(tx) = tx {
        let _ = tx.send(msg);
    }
}

/// Ensures the failure-delivery worker is running.
/// Used only for rare post-enqueue failures (e.g. OS thread exhaustion in `spawn_lane`)
/// so the admission coordinator never attaches to Python or runs Python callbacks.
fn ensure_fail_worker() -> Result<Sender<FailMsg>, String> {
    let mut guard = FAIL_WORKER.lock();
    if let Some(existing) = guard.as_ref() {
        return Ok(existing.tx.clone());
    }
    let (tx, rx) = channel();
    let handle = std::thread::Builder::new()
        .name("bolt-lane-fail".into())
        .spawn(move || fail_worker_main(rx))
        .map_err(|err| err.to_string())?;
    let sender = tx.clone();
    *guard = Some(FailWorkerHandle { tx, handle });
    Ok(sender)
}

fn fail_worker_main(rx: Receiver<FailMsg>) {
    while let Ok(msg) = rx.recv() {
        match msg {
            FailMsg::Jobs { jobs, message } => fail_jobs_while_python_open(jobs, &message),
            FailMsg::Shutdown => {
                // Drain any failures queued before shutdown closed the channel.
                for pending in rx.try_iter() {
                    if let FailMsg::Jobs { jobs, message } = pending {
                        fail_jobs_while_python_open(jobs, &message);
                    }
                }
                break;
            }
        }
    }
}

fn enqueue_failed_jobs(jobs: Vec<Job>, message: &str) {
    if jobs.is_empty() {
        return;
    }
    let message_owned = message.to_owned();
    let tx = {
        let guard = FAIL_WORKER.lock();
        guard.as_ref().map(|w| w.tx.clone())
    };
    let mut jobs = jobs;
    // Try the existing fail worker first; on failure, `jobs` is recovered.
    if let Some(tx) = tx {
        match tx.send(FailMsg::Jobs {
            jobs: std::mem::take(&mut jobs),
            message: message_owned.clone(),
        }) {
            Ok(()) => return,
            Err(std::sync::mpsc::SendError(FailMsg::Jobs { jobs: recovered, .. })) => jobs = recovered,
            Err(_) => {}
        }
    }
    // Fallback: ensure a fail worker and retry with the recovered `jobs`.
    if let Ok(tx) = ensure_fail_worker() {
        match tx.send(FailMsg::Jobs {
            jobs: std::mem::take(&mut jobs),
            message: message_owned.clone(),
        }) {
            Ok(()) => return,
            Err(std::sync::mpsc::SendError(FailMsg::Jobs { jobs: recovered, message })) => {
                fail_jobs_while_python_open(recovered, &message);
                return;
            }
            Err(_) => {}
        }
    }
    // No worker could be started. Complete the jobs inline so every future
    // still gets an error instead of being dropped.
    if !jobs.is_empty() {
        fail_jobs_while_python_open(jobs, &message_owned);
    }
}

fn fail_job_attached(py: Python<'_>, job: Job, message: &str) {
    match job {
        Job::Request { done, .. } => {
            let _ = done.send(Err(LaneError::Stopped));
        }
        Job::Call { future, .. } => {
            let future = future.bind(py);
            // A cancelled future is already terminal.
            if future
                .call_method0(intern!(py, "set_running_or_notify_cancel"))
                .and_then(|v| v.is_truthy())
                .unwrap_or(false)
            {
                let _ = future.call_method1(
                    intern!(py, "set_exception"),
                    (PyRuntimeError::new_err(message.to_owned()).into_value(py),),
                );
            }
        }
        Job::Release { .. } | Job::Stop(_) => {}
    }
}

/// Complete queued jobs with an error, without ever attaching after `PYTHON_CLOSED`.
fn fail_jobs_while_python_open(jobs: Vec<Job>, message: &str) {
    if jobs.is_empty() {
        return;
    }
    let mut py_jobs = Vec::new();
    for job in jobs {
        match job {
            Job::Request { done, .. } => {
                let _ = done.send(Err(LaneError::Stopped));
            }
            Job::Call { .. } => py_jobs.push(job),
            Job::Release { .. } | Job::Stop(_) => {}
        }
    }
    if py_jobs.is_empty() {
        return;
    }
    while_python_open(|| {
        Python::attach(|py| {
            for job in py_jobs {
                fail_job_attached(py, job, message);
            }
        });
    });
}

fn fail_reservation_off_coordinator(reservation: Reservation, err: LaneError) {
    match reservation {
        Reservation::Request { done, .. } => {
            let _ = done.send(Err(err));
        }
        Reservation::RequestLane { state, .. } => {
            let message = match &err {
                LaneError::Stopped => "request lanes stopped".to_owned(),
                LaneError::QueueFull => "request lane queue is full".to_owned(),
                LaneError::SpawnFailed(msg) => format!("could not start a request lane: {msg}"),
                LaneError::Python(py_err) => py_err.to_string(),
            };
            let jobs = {
                let mut lane_state = state.lock();
                match std::mem::replace(&mut *lane_state, LaneState::Failed) {
                    LaneState::Waiting { jobs, .. } => jobs,
                    _ => Vec::new(),
                }
            };
            enqueue_failed_jobs(jobs, &message);
        }
    }
}

/// Reap exited lane handles whose OS threads have actually terminated.
/// Never blocks because `handle.join()` is only called after `is_finished()`.
fn reap_finished(state: &mut SchedulerState, pending_reap: &mut Vec<u64>) -> bool {
    let mut reaped_any = false;
    let mut index = 0;
    while index < pending_reap.len() {
        let id = pending_reap[index];
        let finished = state
            .lanes
            .get(&id)
            .and_then(|entry| entry.handle.as_ref())
            .is_none_or(JoinHandle::is_finished);
        if finished {
            if let Some(mut entry) = state.lanes.remove(&id)
                && let Some(handle) = entry.handle.take()
            {
                let _ = handle.join();
            }
            pending_reap.swap_remove(index);
            reaped_any = true;
        } else {
            index += 1;
        }
    }
    reaped_any
}

/// Reap all finished lane handles directly from `state.lanes`.
/// Used by `stop_idle_lanes()` and `shutdown()`.
fn reap_all_finished(state: &mut SchedulerState) -> usize {
    let finished_ids: Vec<u64> = state
        .lanes
        .iter()
        .filter_map(|(id, entry)| {
            entry
                .handle
                .as_ref()
                .is_some_and(JoinHandle::is_finished)
                .then_some(*id)
        })
        .collect();
    let mut handles = Vec::with_capacity(finished_ids.len());
    for id in finished_ids {
        if let Some(mut entry) = state.lanes.remove(&id)
            && let Some(handle) = entry.handle.take()
        {
            handles.push(handle);
        }
    }
    let count = handles.len();
    for handle in handles {
        let _ = handle.join();
    }
    count
}

fn pop_next_eligible_waiter(state: &mut SchedulerState) -> Option<Reservation> {
    while let Some(mut waiter) = state.waiting.pop_front() {
        if waiter.is_cancelled() {
            // Cancelled waiters already decremented `waiting_active` when cancelled,
            // except a `Request` whose `oneshot::Receiver` dropped without invoking
            // the explicit cancel guard (handled safely via saturating_sub).
            continue;
        }
        // Claim the waiter: it leaves the queue and its count is removed here, so a
        // later cancellation must not decrement `waiting_active` again.
        waiter.mark_claimed();
        state.waiting_active = state.waiting_active.saturating_sub(1);
        return Some(waiter);
    }
    state.waiting_active = 0;
    None
}

fn deliver_lane_to_reservation(lane: IdleLane, reservation: Reservation) {
    match reservation {
        Reservation::Request {
            callable,
            request,
            done,
            cancelled,
            ..
        } => {
            if cancelled.load(Ordering::Acquire) || done.is_closed() {
                // Return unused lane directly to idle list without spawning or running Python.
                return_unused_idle_lane(lane);
                return;
            }
            let job = Job::Request {
                callable,
                request,
                done,
            };
            if let Err(err) = send_job_if_open(&lane.sender, job) {
                if let Job::Request { done, .. } = err.0 {
                    let _ = done.send(Err(LaneError::Stopped));
                }
                notify_coordinator(CoordinatorMsg::Wake);
            }
        }
        Reservation::RequestLane {
            state: lane_state,
            cancelled,
            ..
        } => {
            if cancelled.load(Ordering::Acquire) {
                return_unused_idle_lane(lane);
                return;
            }
            let mut failed_jobs = Vec::new();
            {
                let mut guard = lane_state.lock();
                let LaneState::Waiting { jobs, released, .. } =
                    std::mem::replace(&mut *guard, LaneState::Failed)
                else {
                    drop(guard);
                    return_unused_idle_lane(lane);
                    return;
                };
                for job in jobs {
                    lane.pending.fetch_add(1, Ordering::Relaxed);
                    if let Err(err) = send_job_if_open(&lane.sender, job) {
                        lane.pending.fetch_sub(1, Ordering::Relaxed);
                        failed_jobs.push(err.0);
                    }
                }
                if released {
                    if failed_jobs.is_empty() {
                        release_lane_locked(&lane);
                        *guard = LaneState::Released;
                    } else {
                        *guard = LaneState::Failed;
                    }
                } else if failed_jobs.is_empty() {
                    *guard = LaneState::Owned(lane);
                } else {
                    *guard = LaneState::Failed;
                }
            }
            if !failed_jobs.is_empty() {
                enqueue_failed_jobs(failed_jobs, "request lanes stopped");
            }
        }
    }
}

fn return_unused_idle_lane(lane: IdleLane) {
    let mut guard = state().lock();
    if guard.stopping {
        let sender = lane.sender;
        drop(guard);
        let _ = sender.send(Job::Stop(None));
        return;
    }
    guard.idle.push(lane);
    drop(guard);
    notify_coordinator(CoordinatorMsg::Wake);
}

fn send_job_if_open(sender: &Sender<Job>, job: Job) -> Result<(), SendError<Job>> {
    if state().lock().stopping {
        return Err(SendError(job));
    }
    sender.send(job)
}

/// Pure-Rust admission coordinator.
/// - Never attaches to Python or acquires the GIL.
/// - Never runs Python callbacks.
/// - Never blocks in `JoinHandle::join()`.
/// - Transfers released capacity to one eligible FIFO waiter (no broadcast).
fn admission_main(receiver: Receiver<CoordinatorMsg>) {
    let mut pending_reap: Vec<u64> = Vec::new();
    let mut shutting_down = false;

    loop {
        let msg = if pending_reap.is_empty() {
            match receiver.recv() {
                Ok(msg) => Some(msg),
                Err(_) => break,
            }
        } else {
            match receiver.recv_timeout(REAP_POLL) {
                Ok(msg) => Some(msg),
                Err(RecvTimeoutError::Timeout) => None,
                Err(RecvTimeoutError::Disconnected) => break,
            }
        };

        match msg {
            Some(CoordinatorMsg::Wake) | None => {}
            Some(CoordinatorMsg::Exited(id)) => {
                if !pending_reap.contains(&id) {
                    pending_reap.push(id);
                }
            }
            Some(CoordinatorMsg::Shutdown) => {
                shutting_down = true;
            }
        }

        loop {
            let action = {
                let mut guard = state().lock();
                reap_finished(&mut guard, &mut pending_reap);

                if guard.stopping || shutting_down {
                    let drained: Vec<Reservation> = guard.waiting.drain(..).collect();
                    guard.waiting_active = 0;
                    if drained.is_empty() {
                        break;
                    }
                    CoordinatorAction::DrainStopped(drained)
                } else if guard.waiting.is_empty() {
                    break;
                } else if let Some(lane) = guard.idle.pop() {
                    match pop_next_eligible_waiter(&mut guard) {
                        Some(waiter) => {
                            guard.wake_transfers += 1;
                            CoordinatorAction::Assign(lane, waiter)
                        }
                        None => {
                            guard.idle.push(lane);
                            break;
                        }
                    }
                } else if guard.lanes.len() + guard.pending_spawns < capacity() {
                    match pop_next_eligible_waiter(&mut guard) {
                        Some(waiter) => {
                            guard.pending_spawns += 1;
                            guard.update_live_peak();
                            guard.wake_transfers += 1;
                            CoordinatorAction::Spawn(waiter)
                        }
                        None => break,
                    }
                } else if guard.lanes.len() + guard.pending_spawns < capacity() + over_cap_limit()
                    && over_cap_waiter(&guard)
                {
                    // At capacity with a sync waiter and queue room, spawn a
                    // bounded extra lane instead of blocking the coordinator
                    // when the event loop waits on it. Async waiters and full
                    // queues keep the hard capacity and 503 bounds.
                    match pop_next_eligible_waiter(&mut guard) {
                        Some(waiter) => {
                            guard.pending_spawns += 1;
                            guard.update_live_peak();
                            guard.wake_transfers += 1;
                            CoordinatorAction::Spawn(waiter)
                        }
                        None => break,
                    }
                } else {
                    break;
                }
            };

            match action {
                CoordinatorAction::Assign(lane, waiter) => {
                    deliver_lane_to_reservation(lane, waiter);
                }
                CoordinatorAction::Spawn(waiter) => match spawn_reserved_lane() {
                    Ok((lane, stopped_after_spawn)) => {
                        if stopped_after_spawn {
                            let _ = lane.sender.send(Job::Stop(None));
                            fail_reservation_off_coordinator(waiter, LaneError::Stopped);
                        } else {
                            deliver_lane_to_reservation(lane, waiter);
                        }
                    }
                    Err(err) => {
                        fail_reservation_off_coordinator(waiter, err);
                    }
                },
                CoordinatorAction::DrainStopped(drained) => {
                    for waiter in drained {
                        fail_reservation_off_coordinator(waiter, LaneError::Stopped);
                    }
                    break;
                }
            }
        }

        if shutting_down {
            break;
        }
    }
}

enum CoordinatorAction {
    Assign(IdleLane, Reservation),
    Spawn(Reservation),
    DrainStopped(Vec<Reservation>),
}

/// Spawns one native lane thread for a slot already reserved in `pending_spawns`.
/// Always decrements `pending_spawns` exactly once on both success and failure.
fn spawn_reserved_lane() -> Result<(IdleLane, bool), LaneError> {
    #[cfg(test)]
    {
        let remaining = TEST_SPAWN_FAIL_COUNT.load(Ordering::Relaxed);
        if remaining > 0
            && TEST_SPAWN_FAIL_COUNT
                .compare_exchange(
                    remaining,
                    remaining - 1,
                    Ordering::AcqRel,
                    Ordering::Relaxed,
                )
                .is_ok()
        {
            let mut guard = state().lock();
            guard.pending_spawns = guard.pending_spawns.saturating_sub(1);
            return Err(LaneError::SpawnFailed("injected spawn failure".to_owned()));
        }
    }

    let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let (sender, receiver) = channel::<Job>();
    let lane_sender = sender.clone();
    let pending = Arc::new(AtomicUsize::new(0));
    let lane_pending = Arc::clone(&pending);

    let spawned = std::thread::Builder::new()
        .name(format!("bolt-lane-{id}"))
        .spawn(move || lane_main(id, lane_sender, lane_pending, receiver));

    match spawned {
        Ok(handle) => {
            let mut guard = state().lock();
            guard.pending_spawns = guard.pending_spawns.saturating_sub(1);
            let stopping = guard.stopping;
            guard.lanes.insert(
                id,
                LaneEntry {
                    sender: sender.clone(),
                    handle: Some(handle),
                },
            );
            guard.spawned_total += 1;
            guard.update_live_peak();
            Ok((
                IdleLane {
                    id,
                    sender,
                    pending,
                },
                stopping,
            ))
        }
        Err(err) => {
            let mut guard = state().lock();
            guard.pending_spawns = guard.pending_spawns.saturating_sub(1);
            Err(LaneError::SpawnFailed(err.to_string()))
        }
    }
}

/// Ensures `ExitGuard::drop` notifies the coordinator even if `lane_main` panics.
struct ExitGuard {
    id: u64,
}

impl Drop for ExitGuard {
    fn drop(&mut self) {
        notify_coordinator(CoordinatorMsg::Exited(self.id));
    }
}

fn lane_main(id: u64, sender: Sender<Job>, pending: Arc<AtomicUsize>, receiver: Receiver<Job>) {
    let _exit_guard = ExitGuard { id };
    let started = while_python_open(|| {
        crate::state::pin_python_thread_state();
        call_concurrency("mark_lane_thread");
    });
    if !started {
        let remaining: Vec<Job> = receiver.try_iter().collect();
        fail_jobs_while_python_open(remaining, "request lane stopped");
        return;
    }
    let idle = idle_time();
    // The spawner owns a new lane, so the first job arrives with no idle wait.
    let mut owned = true;
    let mut stopped = None;
    // An async request is open from its first `Call` to its `Release`.
    let mut request_open = false;
    let mut failed_jobs: Vec<Job> = Vec::new();
    loop {
        let job = if owned {
            match receiver.recv() {
                Ok(job) => job,
                Err(_) => break,
            }
        } else {
            match receiver.recv_timeout(idle) {
                Ok(job) => job,
                Err(RecvTimeoutError::Timeout) => {
                    let mut guard = state().lock();
                    match guard.idle.iter().position(|lane| lane.id == id) {
                        // Still in the list under the lock: no owner, no job in flight.
                        Some(index) => {
                            guard.idle.remove(index);
                            break;
                        }
                        // An owner took this lane. Its job arrives soon.
                        None => {
                            owned = true;
                            continue;
                        }
                    }
                }
                Err(RecvTimeoutError::Disconnected) => break,
            }
        };
        // The server stopped, so no request waits for a result. Do not run
        // the job: it could attach to Python after `shutdown` stopped its wait.
        if state().lock().stopping {
            match job {
                Job::Stop(ack) => stopped = ack,
                other => failed_jobs.push(other),
            }
            break;
        }
        owned = true;
        match job {
            Job::Request {
                callable,
                request,
                done,
            } => {
                let result =
                    Python::attach(|py| callable.call1(py, (request,)).map_err(LaneError::Python));
                // Go idle before the result leaves. The next request of this
                // client can then take this lane, and does not start a new one.
                owned = false;
                let stopping = !go_idle(id, &sender, &pending);
                // The receiver is gone when the client disconnected.
                drop(done.send(result));
                if stopping {
                    break;
                }
            }
            Job::Call {
                func,
                args,
                kwargs,
                future,
            } => Python::attach(|py| {
                if !request_open {
                    request_open = true;
                    call_concurrency_attached(py, "open_lane_request");
                }
                run_call(py, func, args, kwargs, future, &pending);
            }),
            Job::Release { listed } => {
                // A `Release` follows at least one `Call`.
                request_open = false;
                call_concurrency("close_lane_request");
                owned = false;
                // A listed lane can have jobs of its next owner after this one,
                // so it must not stop here. A lane that `RequestLane::release`
                // did not list goes idle now, after the calls of its request.
                if !listed && !go_idle(id, &sender, &pending) {
                    break;
                }
            }
            Job::Stop(ack) => {
                stopped = ack;
                break;
            }
        }
    }
    failed_jobs.extend(receiver.try_iter());
    fail_jobs_while_python_open(failed_jobs, "request lane stopped");
    while_python_open(|| {
        call_concurrency("close_lane_connections");
        crate::state::unpin_python_thread_state();
    });
    if let Some(ack) = stopped {
        let _ = ack.send(());
    }
}

/// Run `work` unless `shutdown` stopped its wait for the lanes. Return false
/// when the work did not run.
fn while_python_open(work: impl FnOnce()) -> bool {
    let _gate = PYTHON_GATE.read();
    let open = !PYTHON_CLOSED.load(Ordering::SeqCst);
    if open {
        work();
    }
    open
}

/// Put the lane on the idle list. Return false when the server stops.
fn go_idle(id: u64, sender: &Sender<Job>, pending: &Arc<AtomicUsize>) -> bool {
    let mut guard = state().lock();
    // Read the flag under the lock: `shutdown` empties the list under it.
    if guard.stopping {
        return false;
    }
    guard.idle.push(IdleLane {
        id,
        sender: sender.clone(),
        pending: Arc::clone(pending),
    });
    drop(guard);
    notify_coordinator(CoordinatorMsg::Wake);
    true
}

/// Complete a `concurrent.futures.Future` with the result of `func(*args, **kwargs)`.
fn run_call(
    py: Python<'_>,
    func: Py<PyAny>,
    args: Py<PyTuple>,
    kwargs: Option<Py<PyDict>>,
    future: Py<PyAny>,
    pending: &AtomicUsize,
) {
    let future = future.bind(py);
    let called = match future.call_method0(intern!(py, "set_running_or_notify_cancel")) {
        Ok(running) if !running.is_truthy().unwrap_or(false) => Ok(None),
        Ok(_) => Ok(Some(func.call(
            py,
            args.bind(py),
            kwargs.as_ref().map(|k| k.bind(py)),
        ))),
        Err(err) => Err(err),
    };
    // The call ended. Count it before the future completes. Thus the request
    // that awaits the future sees no pending call when it releases the lane.
    pending.fetch_sub(1, Ordering::Release);
    let outcome = match called {
        Ok(None) => return,
        Ok(Some(Ok(value))) => future.call_method1(intern!(py, "set_result"), (value,)),
        Ok(Some(Err(err))) => {
            future.call_method1(intern!(py, "set_exception"), (err.into_value(py),))
        }
        Err(err) => Err(err),
    };
    if let Err(err) = outcome {
        log::error!("request lane could not complete a future: {err}");
    }
}

/// Call a no-argument function of `django_bolt.concurrency` on the lane thread.
fn call_concurrency(function: &str) {
    Python::attach(|py| call_concurrency_attached(py, function));
}

fn call_concurrency_attached(py: Python<'_>, function: &str) {
    let called = py
        .import(intern!(py, "django_bolt.concurrency"))
        .and_then(|module| module.call_method0(function));
    if let Err(err) = called {
        log::warn!("request lane: {function} failed: {err}");
    }
}

fn enqueue_reservation(reservation: Reservation) -> Result<(), LaneError> {
    let limit = max_waiters();
    {
        if state().lock().stopping {
            return Err(LaneError::Stopped);
        }
    }
    let coordinator_tx = ensure_coordinator().map_err(LaneError::SpawnFailed)?;
    {
        let mut guard = state().lock();
        if guard.stopping {
            return Err(LaneError::Stopped);
        }
        if guard.waiting_active >= limit {
            guard.rejected_queue_full += 1;
            return Err(LaneError::QueueFull);
        }
        guard.waiting_active += 1;
        if guard.waiting_active > guard.peak_waiting {
            guard.peak_waiting = guard.waiting_active;
        }
        guard.waiting.push_back(reservation);
    }
    let _ = coordinator_tx.send(CoordinatorMsg::Wake);
    Ok(())
}

/// Cancel a still-queued reservation, or a claimed one (which already had its
/// `waiting_active` count removed on claim and must not be decremented again).
///
/// Takes the scheduler lock across the compare-and-swap so the claim in
/// `pop_next_eligible_waiter` and this cancel cannot both decrement for the same
/// reservation. Only the first cancellation wins.
fn cancel_queued_flag(cancelled: &AtomicBool, claimed: Option<&AtomicBool>) {
    let mut guard = state().lock();
    if cancelled
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_err()
    {
        return;
    }
    if claimed.is_some_and(|claimed| claimed.load(Ordering::Acquire)) {
        // Already claimed by the coordinator; `waiting_active` was decremented
        // when it was popped. Do not decrement again.
        return;
    }
    guard.waiting_active = guard.waiting_active.saturating_sub(1);
    guard.compact_waiting_if_needed(max_waiters());
}

struct RequestCancelGuard {
    cancelled: Arc<AtomicBool>,
    claimed: Arc<AtomicBool>,
    completed: bool,
    /// False when admission failed, so the guard must not cancel anything.
    armed: bool,
}

impl Drop for RequestCancelGuard {
    fn drop(&mut self) {
        if self.armed && !self.completed {
            cancel_queued_flag(&self.cancelled, Some(&self.claimed));
        }
    }
}

/// Run `callable(request)` on a lane. The future resolves with the result.
///
/// `RequestCancelGuard` is moved into the returned future and its `completed`
/// field is read by `Drop` (cancels the queued flag if the future never
/// completes). Rust's `unused_variables`/`unused_assignments` lints cannot see
/// that `Drop` reads `completed`, so allow them here.
#[allow(unused_variables, unused_assignments)]
pub fn dispatch(
    callable: Py<PyAny>,
    request: Py<PyAny>,
) -> impl std::future::Future<Output = Result<Py<PyAny>, LaneError>> + Send + 'static {
    let (done, result) = oneshot::channel();
    let cancelled = Arc::new(AtomicBool::new(false));
    let claimed = Arc::new(AtomicBool::new(false));
    let submitted = enqueue_reservation(Reservation::Request {
        callable,
        request,
        done,
        cancelled: Arc::clone(&cancelled),
        claimed: Arc::clone(&claimed),
    });
    // Build the guard before the future is returned so dropping an unpolled
    // future still cancels an admitted reservation. A failed admission is not
    // armed.
    let mut guard = RequestCancelGuard {
        cancelled: Arc::clone(&cancelled),
        claimed: Arc::clone(&claimed),
        completed: false,
        armed: submitted.is_ok(),
    };
    async move {
        let mut guard = guard;
        let outcome = match submitted {
            Ok(()) => result.await.unwrap_or_else(|_| Err(LaneError::Stopped)),
            Err(e) => Err(e),
        };
        guard.completed = true;
        outcome
    }
}

/// Stop all lanes, fail all waiting reservations and queued jobs, stop the
/// coordinator and failure worker, and close the Python gate.
///
/// The server calls this after it stopped, before Python exits. Return the
/// count of lanes that did not terminate within `STOP_WAIT`.
pub fn shutdown() -> usize {
    let (lanes, drained_waiters) = {
        let mut guard = state().lock();
        guard.stopping = true;
        guard.idle.clear();
        let lanes: Vec<Sender<Job>> = guard.lanes.values().map(|e| e.sender.clone()).collect();
        let drained_waiters: Vec<Reservation> = guard.waiting.drain(..).collect();
        guard.waiting_active = 0;
        (lanes, drained_waiters)
    };

    // Signal and take the coordinator handle outside `state()`.
    let coordinator = COORDINATOR.lock().take();
    if let Some(coord) = coordinator.as_ref() {
        let _ = coord.tx.send(CoordinatorMsg::Shutdown);
    }

    for sender in lanes {
        let _ = sender.send(Job::Stop(None));
    }

    // Fail drained waiting reservations directly on this thread (before PYTHON_CLOSED).
    let mut failed_jobs = Vec::new();
    for waiter in drained_waiters {
        match waiter {
            Reservation::Request { done, .. } => {
                let _ = done.send(Err(LaneError::Stopped));
            }
            Reservation::RequestLane {
                state: lane_state, ..
            } => {
                let mut ls = lane_state.lock();
                if let LaneState::Waiting { jobs, .. } =
                    std::mem::replace(&mut *ls, LaneState::Failed)
                {
                    failed_jobs.extend(jobs);
                }
            }
        }
    }
    fail_jobs_while_python_open(failed_jobs, "request lanes stopped");

    let deadline = Instant::now() + STOP_WAIT;

    // Wait for the coordinator to exit first so it cannot enqueue new work.
    if let Some(coord) = coordinator {
        while !coord.handle.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(1));
        }
        if coord.handle.is_finished() {
            let _ = coord.handle.join();
        }
    }

    // Wait for all lanes and any in-flight spawn to finish.
    loop {
        let remaining = {
            let mut guard = state().lock();
            reap_all_finished(&mut guard);
            guard.lanes.len() + guard.pending_spawns
        };
        if remaining == 0 || Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(1));
    }

    // Stop the failure worker after the coordinator and before closing Python.
    let fail_worker = FAIL_WORKER.lock().take();
    if let Some(worker) = fail_worker {
        let _ = worker.tx.send(FailMsg::Shutdown);
        while !worker.handle.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(1));
        }
        if worker.handle.is_finished() {
            let _ = worker.handle.join();
        }
    }

    // A lane that reads the flag after this does not attach. Wait, up to the
    // same limit, for a lane that read it before.
    PYTHON_CLOSED.store(true, Ordering::SeqCst);
    drop(PYTHON_GATE.try_write_until(deadline));

    let mut guard = state().lock();
    reap_all_finished(&mut guard);
    guard.lanes.len() + guard.pending_spawns
}

/// Stop all idle lanes and wait until each one closed its database connections
/// and terminated. Does NOT set `stopping` permanently, so later `TestClient`
/// instances in the same process keep working.
#[pyfunction]
pub fn stop_idle_lanes(py: Python<'_>) {
    py.detach(|| {
        let deadline = Instant::now() + STOP_WAIT;
        loop {
            let idle = {
                let mut guard = state().lock();
                std::mem::take(&mut guard.idle)
            };
            let (ack, stopped) = channel();
            for lane in idle {
                let _ = lane.sender.send(Job::Stop(Some(ack.clone())));
            }
            drop(ack);
            while stopped.recv().is_ok() {}
            let remaining = {
                let mut guard = state().lock();
                reap_all_finished(&mut guard);
                guard.lanes.len() + guard.pending_spawns
            };
            if remaining == 0 || Instant::now() >= deadline {
                return;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    });
}

/// Return read-only native lane scheduler statistics.
#[pyfunction]
pub fn lane_stats(py: Python<'_>) -> PyResult<Py<PyDict>> {
    let stats = {
        let mut guard = state().lock();
        reap_all_finished(&mut guard);
        (
            capacity(),
            max_waiters(),
            guard.lanes.len(),
            guard.idle.len(),
            guard.pending_spawns,
            guard.waiting_active,
            guard.waiting.len(),
            guard.spawned_total,
            guard.peak_live_plus_spawning,
            guard.peak_waiting,
            guard.rejected_queue_full,
            guard.wake_transfers,
            guard.stopping,
        )
    };
    let coordinator_running = COORDINATOR.lock().is_some();
    let dict = PyDict::new(py);
    dict.set_item("capacity", stats.0)?;
    dict.set_item("max_waiters", stats.1)?;
    dict.set_item("live", stats.2)?;
    dict.set_item("idle", stats.3)?;
    dict.set_item("pending_spawns", stats.4)?;
    dict.set_item("waiting", stats.5)?;
    dict.set_item("waiting_entries", stats.6)?;
    dict.set_item("spawned_total", stats.7)?;
    dict.set_item("peak_live_plus_spawning", stats.8)?;
    dict.set_item("peak_waiting", stats.9)?;
    dict.set_item("rejected_queue_full", stats.10)?;
    dict.set_item("wake_transfers", stats.11)?;
    dict.set_item("stopping", stats.12)?;
    dict.set_item("coordinator_running", coordinator_running)?;
    Ok(dict.unbind())
}

/// The lane of one async request. It takes a lane at the first `submit`, so a
/// request with no sync work costs nothing. asgiref uses it as an executor.
#[pyclass(module = "django_bolt._core")]
pub struct RequestLane {
    state: Arc<Mutex<LaneState>>,
}

enum LaneState {
    New,
    Waiting {
        jobs: Vec<Job>,
        released: bool,
        claimed: Arc<AtomicBool>,
        cancelled: Arc<AtomicBool>,
    },
    Owned(IdleLane),
    Released,
    Failed,
}

fn release_lane_locked(lane: &IdleLane) {
    // Hold `state()` from the send to the push so a lane cannot hit idle timeout
    // before entering `idle`, while preserving FIFO channel order for cleanup.
    let mut guard = state().lock();
    let listed = !guard.stopping && lane.pending.load(Ordering::Acquire) == 0;
    if lane.sender.send(Job::Release { listed }).is_err() {
        return;
    }
    if listed {
        guard.idle.push(IdleLane {
            id: lane.id,
            sender: lane.sender.clone(),
            pending: Arc::clone(&lane.pending),
        });
        drop(guard);
        notify_coordinator(CoordinatorMsg::Wake);
    }
}

#[pymethods]
impl RequestLane {
    #[new]
    fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(LaneState::New)),
        }
    }

    /// Run `func(*args, **kwargs)` on the lane. Return a `concurrent.futures.Future`.
    #[pyo3(signature = (func, *args, **kwargs))]
    fn submit(
        &self,
        py: Python<'_>,
        func: Py<PyAny>,
        args: Py<PyTuple>,
        kwargs: Option<Py<PyDict>>,
    ) -> PyResult<Py<PyAny>> {
        let future = FUTURE_CLASS
            .get_or_try_init(py, || {
                py.import(intern!(py, "concurrent.futures"))?
                    .getattr(intern!(py, "Future"))
                    .map(Bound::unbind)
            })?
            .call0(py)?;
        let job = Job::Call {
            func,
            args,
            kwargs,
            future: future.clone_ref(py),
        };
        let mut lane_state = self.state.lock();
        match &mut *lane_state {
            LaneState::New => {
                let cancelled = Arc::new(AtomicBool::new(false));
                let claimed = Arc::new(AtomicBool::new(false));
                let reservation = Reservation::RequestLane {
                    state: Arc::clone(&self.state),
                    cancelled: Arc::clone(&cancelled),
                    claimed: Arc::clone(&claimed),
                };
                *lane_state = LaneState::Waiting {
                    jobs: vec![job],
                    released: false,
                    claimed: Arc::clone(&claimed),
                    cancelled,
                };
                drop(lane_state);
                if let Err(err) = enqueue_reservation(reservation) {
                    let mut ls = self.state.lock();
                    *ls = LaneState::Failed;
                    return Err(err.into());
                }
            }
            LaneState::Waiting {
                jobs,
                released: false,
                ..
            } => jobs.push(job),
            LaneState::Owned(lane) => {
                lane.pending.fetch_add(1, Ordering::Relaxed);
                if send_job_if_open(&lane.sender, job).is_err() {
                    lane.pending.fetch_sub(1, Ordering::Relaxed);
                    return Err(PyRuntimeError::new_err("request lane stopped"));
                }
            }
            _ => return Err(PyRuntimeError::new_err("request lane stopped")),
        }
        Ok(future)
    }

    /// Cancel a waiting reservation if no lane has been assigned yet.
    /// Does nothing if a lane already owns this request (running calls must finish).
    fn cancel_waiting(&self) -> bool {
        let mut lane_state = self.state.lock();
        if let LaneState::Waiting {
            cancelled,
            claimed,
            ..
        } = &*lane_state
        {
            let flag = Arc::clone(cancelled);
            let claimed_flag = Arc::clone(claimed);
            *lane_state = LaneState::Released;
            drop(lane_state);
            if claimed_flag.load(Ordering::Acquire) {
                // The coordinator already popped this lane reservation and
                // removed its count. Cancelling must not remove it again.
                cancel_queued_flag(&flag, Some(&claimed_flag));
                return true;
            }
            // Still waiting (never claimed), so this cancellation is the one that
            // removes its count.
            cancel_queued_flag(&flag, None);
            return true;
        }
        false
    }

    /// Give the lane back. The request calls this at its end, before the
    /// response leaves.
    ///
    /// A lane with no pending call goes into the idle list here, not when its
    /// thread runs the `Release`. The next request of the client can then
    /// take this lane at once. The channel keeps the order: the lane closes
    /// this request before it runs the next one.
    ///
    /// A lane that still runs a call of this request goes to no other
    /// request. Its thread puts it in the idle list after that call.
    fn release(&self) {
        let mut lane_state = self.state.lock();
        match &mut *lane_state {
            LaneState::Waiting { released, .. } => *released = true,
            _ => {
                if let LaneState::Owned(lane) =
                    std::mem::replace(&mut *lane_state, LaneState::Released)
                {
                    release_lane_locked(&lane);
                }
            }
        }
    }
}

impl Drop for RequestLane {
    fn drop(&mut self) {
        self.release();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The tests that touch global scheduler state run one at a time.
    static GLOBALS: Mutex<()> = Mutex::new(());

    fn reset_test_scheduler(max_lanes: usize, max_waiters: usize) {
        let _ = shutdown();
        TEST_CAPACITY_OVERRIDE.store(max_lanes, Ordering::Relaxed);
        TEST_MAX_WAITERS_OVERRIDE.store(max_waiters, Ordering::Relaxed);
        TEST_SPAWN_FAIL_COUNT.store(0, Ordering::Relaxed);
        TEST_OVER_CAP_LANES.store(0, Ordering::Relaxed);
        {
            let mut guard = state().lock();
            *guard = SchedulerState::new_with_maps();
        }
        PYTHON_CLOSED.store(false, Ordering::SeqCst);
    }

    /// A request lane with no lane thread. The receiver gets its jobs.
    fn request_lane(id: u64, pending: usize) -> (RequestLane, Receiver<Job>) {
        let (sender, receiver) = channel::<Job>();
        let lane = RequestLane {
            state: Arc::new(Mutex::new(LaneState::Owned(IdleLane {
                id,
                sender,
                pending: Arc::new(AtomicUsize::new(pending)),
            }))),
        };
        (lane, receiver)
    }

    /// Remove the lane from the idle list. Return true when it was there.
    fn take_idle(id: u64) -> bool {
        let mut guard = state().lock();
        let index = guard.idle.iter().position(|lane| lane.id == id);
        index.map(|index| guard.idle.remove(index)).is_some()
    }

    fn list_busy_lane(id: u64) -> Receiver<Job> {
        let (sender, receiver) = channel::<Job>();
        let handle = std::thread::spawn(|| {
            // Exits only when `sender` is dropped or test ends.
            std::thread::sleep(STOP_WAIT * 3);
        });
        state().lock().lanes.insert(
            id,
            LaneEntry {
                sender,
                handle: Some(handle),
            },
        );
        receiver
    }

    #[test]
    fn release_lists_a_lane_with_no_pending_call() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let (lane, receiver) = request_lane(u64::MAX - 1, 0);
        lane.release();

        assert!(matches!(
            receiver.try_recv(),
            Ok(Job::Release { listed: true })
        ));
        assert!(receiver.try_recv().is_err());
        assert!(take_idle(u64::MAX - 1));
    }

    #[test]
    fn release_does_not_list_a_lane_with_a_pending_call() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let (lane, receiver) = request_lane(u64::MAX - 2, 1);
        lane.release();

        assert!(matches!(
            receiver.try_recv(),
            Ok(Job::Release { listed: false })
        ));
        assert!(receiver.try_recv().is_err());
        assert!(!take_idle(u64::MAX - 2));
    }

    #[test]
    fn release_during_shutdown_does_not_list_the_lane() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let (lane, receiver) = request_lane(u64::MAX, 0);
        state().lock().stopping = true;
        lane.release();
        state().lock().stopping = false;

        assert!(matches!(
            receiver.try_recv(),
            Ok(Job::Release { listed: false })
        ));
        assert!(receiver.try_recv().is_err());
        assert!(!take_idle(u64::MAX));
    }

    #[test]
    fn drop_releases_the_lane() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let (lane, receiver) = request_lane(u64::MAX - 3, 0);
        drop(lane);

        assert!(matches!(
            receiver.try_recv(),
            Ok(Job::Release { listed: true })
        ));
        assert!(take_idle(u64::MAX - 3));
    }

    #[test]
    fn release_while_waiting_preserves_queued_work() {
        let lane = RequestLane {
            state: Arc::new(Mutex::new(LaneState::Waiting {
                jobs: Vec::new(),
                released: false,
                claimed: Arc::new(AtomicBool::new(false)),
                cancelled: Arc::new(AtomicBool::new(false)),
            })),
        };
        lane.release();
        assert!(matches!(
            &*lane.state.lock(),
            LaneState::Waiting { released: true, .. }
        ));
    }

    #[test]
    fn no_lane_starts_during_shutdown() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        state().lock().stopping = true;
        Python::initialize();
        let (done, _rx) = oneshot::channel();
        let res = Python::attach(|py| {
            let noop = py.None();
            let req = py.None();
            enqueue_reservation(Reservation::Request {
                callable: noop,
                request: req,
                done,
                cancelled: Arc::new(AtomicBool::new(false)),
                claimed: Arc::new(AtomicBool::new(false)),
            })
        });
        assert!(matches!(res, Err(LaneError::Stopped)));
        assert!(state().lock().lanes.is_empty());
    }

    #[test]
    fn run_call_completes_the_future_and_skips_a_cancelled_one() {
        Python::initialize();
        Python::attach(|py| {
            let code = c"from concurrent.futures import Future\n\
                calls = []\n\
                def work(value, fail=False):\n    \
                    calls.append(value)\n    \
                    if fail:\n        \
                        raise ValueError(value)\n    \
                    return value * 2\n";
            let module = PyModule::from_code(py, code, c"lane_calls.py", c"lane_calls").unwrap();
            let work = || module.getattr("work").unwrap().unbind();
            let future = || module.getattr("Future").unwrap().call0().unwrap();
            let args = |value: i32| PyTuple::new(py, [value]).unwrap().unbind();
            let calls = || -> Vec<i32> { module.getattr("calls").unwrap().extract().unwrap() };
            let pending = AtomicUsize::new(3);

            let cancelled = future();
            cancelled.call_method0("cancel").unwrap();
            run_call(py, work(), args(1), None, cancelled.unbind(), &pending);
            assert_eq!(calls(), Vec::<i32>::new());
            assert_eq!(pending.load(Ordering::Relaxed), 2);

            let done = future();
            run_call(py, work(), args(21), None, done.clone().unbind(), &pending);
            assert!(done.call_method0("done").unwrap().is_truthy().unwrap());
            let result: i32 = done.call_method0("result").unwrap().extract().unwrap();
            assert_eq!(result, 42);
            assert_eq!(pending.load(Ordering::Relaxed), 1);

            let failed = future();
            let kwargs = PyDict::new(py);
            kwargs.set_item("fail", true).unwrap();
            let kwargs = Some(kwargs.unbind());
            run_call(
                py,
                work(),
                args(3),
                kwargs,
                failed.clone().unbind(),
                &pending,
            );
            assert!(failed.call_method0("done").unwrap().is_truthy().unwrap());
            let error = failed.call_method0("exception").unwrap();
            assert!(error.is_instance_of::<pyo3::exceptions::PyValueError>());
            assert_eq!(calls(), vec![21, 3]);
            assert_eq!(pending.load(Ordering::Relaxed), 0);
        });
    }

    #[test]
    fn shutdown_waits_the_stop_time_for_a_busy_lane_and_counts_it() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let receiver = list_busy_lane(u64::MAX - 6);
        let started = Instant::now();

        let busy = shutdown();
        let waited = started.elapsed();

        assert_eq!(busy, 1);
        assert!(waited >= STOP_WAIT, "{waited:?}");
        assert!(matches!(receiver.try_recv(), Ok(Job::Stop(None))));
        reset_test_scheduler(4, 16);
    }

    #[test]
    fn stop_idle_lanes_stops_an_idle_lane_and_waits_the_stop_time_for_a_busy_one() {
        let _globals = GLOBALS.lock();
        reset_test_scheduler(4, 16);
        let busy = list_busy_lane(u64::MAX - 7);
        let (sender, idle_jobs) = channel::<Job>();
        state().lock().idle.push(IdleLane {
            id: u64::MAX - 8,
            sender,
            pending: Arc::new(AtomicUsize::new(0)),
        });
        let idle_lane = std::thread::spawn(move || {
            let mut stops = 0;
            while let Ok(job) = idle_jobs.recv() {
                if let Job::Stop(Some(ack)) = job {
                    stops += 1;
                    let _ = ack.send(());
                }
            }
            stops
        });
        let started = Instant::now();

        Python::initialize();
        Python::attach(stop_idle_lanes);
        let waited = started.elapsed();

        assert!(waited >= STOP_WAIT, "{waited:?}");
        assert!(busy.try_recv().is_err());
        assert!(
            state()
                .lock()
                .idle
                .iter()
                .all(|lane| lane.id != u64::MAX - 8)
        );
        assert_eq!(idle_lane.join().unwrap(), 1);
        reset_test_scheduler(4, 16);
    }

    #[test]
    fn global_capacity_bounds_mixed_workloads_and_fifo_transfers() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(2, 16);

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        // Drive directly via Rust callbacks using a Python callable class.
        let active = Arc::new(AtomicUsize::new(0));
        let peak = Arc::new(AtomicUsize::new(0));
        let release_events: Vec<Arc<parking_lot::Condvar>> = (0..6)
            .map(|_| Arc::new(parking_lot::Condvar::new()))
            .collect();
        let release_flags: Vec<Arc<Mutex<bool>>> =
            (0..6).map(|_| Arc::new(Mutex::new(false))).collect();

        #[pyclass]
        struct Waiter {
            idx: usize,
            active: Arc<AtomicUsize>,
            peak: Arc<AtomicUsize>,
            started: Sender<usize>,
            order: Arc<Mutex<Vec<usize>>>,
            flag: Arc<Mutex<bool>>,
            cv: Arc<parking_lot::Condvar>,
        }

        #[pymethods]
        impl Waiter {
            fn __call__(&self, py: Python<'_>, _req: Py<PyAny>) -> usize {
                let now = self.active.fetch_add(1, Ordering::AcqRel) + 1;
                self.peak.fetch_max(now, Ordering::AcqRel);
                self.order.lock().push(self.idx);
                let _ = self.started.send(self.idx);
                py.detach(|| {
                    let mut done = self.flag.lock();
                    while !*done {
                        self.cv.wait(&mut done);
                    }
                });
                self.active.fetch_sub(1, Ordering::AcqRel);
                self.idx
            }
        }

        let (started_tx, started_rx) = channel::<usize>();
        let order = Arc::new(Mutex::new(Vec::new()));

        rt.block_on(async {
            let mut handles = Vec::new();
            // First 2 fill capacity=2.
            for idx in 0..2 {
                let cb = Python::attach(|py| {
                    Py::new(
                        py,
                        Waiter {
                            idx,
                            active: Arc::clone(&active),
                            peak: Arc::clone(&peak),
                            started: started_tx.clone(),
                            order: Arc::clone(&order),
                            flag: Arc::clone(&release_flags[idx]),
                            cv: Arc::clone(&release_events[idx]),
                        },
                    )
                    .unwrap()
                    .into_any()
                });
                let req = Python::attach(|py| py.None());
                let fut = dispatch(cb, req);
                handles.push(tokio::spawn(fut));
            }
            assert!(started_rx.recv_timeout(Duration::from_secs(5)).is_ok());
            assert!(started_rx.recv_timeout(Duration::from_secs(5)).is_ok());

            // Enqueue 4 more deterministically in FIFO order (2, 3, 4, 5).
            for idx in 2..6 {
                let cb = Python::attach(|py| {
                    Py::new(
                        py,
                        Waiter {
                            idx,
                            active: Arc::clone(&active),
                            peak: Arc::clone(&peak),
                            started: started_tx.clone(),
                            order: Arc::clone(&order),
                            flag: Arc::clone(&release_flags[idx]),
                            cv: Arc::clone(&release_events[idx]),
                        },
                    )
                    .unwrap()
                    .into_any()
                });
                let req = Python::attach(|py| py.None());
                let before = state().lock().waiting_active;
                let fut = dispatch(cb, req);
                handles.push(tokio::spawn(fut));
                // Ensure strict FIFO insertion order before enqueueing the next waiter.
                let deadline = Instant::now() + Duration::from_secs(5);
                while state().lock().waiting_active != before + 1 && Instant::now() < deadline {
                    std::thread::yield_now();
                }
            }

            // Confirm no 3rd lane started.
            assert!(started_rx.recv_timeout(Duration::from_millis(80)).is_err());
            let deadline = Instant::now() + Duration::from_secs(5);
            let (lanes, pending) = loop {
                if let Some(guard) = state().try_lock() {
                    break (guard.lanes.len(), guard.pending_spawns);
                }
                if Instant::now() >= deadline {
                    panic!("deadlock: could not acquire state lock");
                }
                std::thread::yield_now();
            };
            assert_eq!(lanes + pending, 2);

            // Release one at a time and verify FIFO order.
            for idx in 0..6 {
                *release_flags[idx].lock() = true;
                release_events[idx].notify_all();
                if idx < 4 {
                    let next = started_rx.recv_timeout(Duration::from_secs(5)).unwrap();
                    assert_eq!(next, idx + 2);
                }
            }

            for (idx, h) in handles.into_iter().enumerate() {
                let out = h.await.unwrap().unwrap();
                let value: usize = Python::attach(|py| out.extract(py).unwrap());
                assert_eq!(value, idx);
            }
        });

        let guard = state().lock();
        assert_eq!(peak.load(Ordering::Acquire), 2);
        assert!(guard.peak_live_plus_spawning <= 2);
        assert_eq!(guard.spawned_total, 2);
        assert_eq!(guard.wake_transfers, 6);
        assert_eq!(guard.waiting_active, 0);
        drop(guard);
        let recorded = order.lock().clone();
        assert_eq!(recorded.len(), 6);
        assert!(recorded[..2].contains(&0) && recorded[..2].contains(&1));
        assert_eq!(&recorded[2..], &[2, 3, 4, 5]);
        reset_test_scheduler(4, 16);
    }

    #[test]
    fn queue_full_rejects_deterministically_and_recovers() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 2);

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        let (started_tx, started_rx) = channel::<()>();
        let release = Arc::new((Mutex::new(false), parking_lot::Condvar::new()));

        #[pyclass]
        struct Blocker {
            started: Sender<()>,
            release: Arc<(Mutex<bool>, parking_lot::Condvar)>,
        }

        #[pymethods]
        impl Blocker {
            fn __call__(&self, py: Python<'_>, _req: Py<PyAny>) -> i32 {
                let _ = self.started.send(());
                py.detach(|| {
                    let (lock, cv) = &*self.release;
                    let mut done = lock.lock();
                    while !*done {
                        cv.wait(&mut done);
                    }
                });
                7
            }
        }

        rt.block_on(async {
            let make_cb = || {
                Python::attach(|py| {
                    Py::new(
                        py,
                        Blocker {
                            started: started_tx.clone(),
                            release: Arc::clone(&release),
                        },
                    )
                    .unwrap()
                    .into_any()
                })
            };
            let req = || Python::attach(|py| py.None());

            let h0 = tokio::spawn(dispatch(make_cb(), req()));
            started_rx.recv_timeout(Duration::from_secs(5)).unwrap();

            let h1 = tokio::spawn(dispatch(make_cb(), req()));
            let h2 = tokio::spawn(dispatch(make_cb(), req()));
            let deadline = Instant::now() + Duration::from_secs(5);
            while state().lock().waiting_active < 2 && Instant::now() < deadline {
                std::thread::yield_now();
            }

            // Queue is full (max_waiters=2). Next caller fails immediately with QueueFull.
            let overflow = dispatch(make_cb(), req()).await;
            assert!(matches!(overflow, Err(LaneError::QueueFull)));
            assert_eq!(state().lock().rejected_queue_full, 1);

            // Release all work and verify queued callers complete cleanly.
            *release.0.lock() = true;
            release.1.notify_all();
            let h0_val = h0.await.unwrap().unwrap();
            let h1_val = h1.await.unwrap().unwrap();
            let h2_val = h2.await.unwrap().unwrap();
            assert_eq!(Python::attach(|py| h0_val.extract::<i32>(py).unwrap()), 7);
            assert_eq!(Python::attach(|py| h1_val.extract::<i32>(py).unwrap()), 7);
            assert_eq!(Python::attach(|py| h2_val.extract::<i32>(py).unwrap()), 7);
        });

        reset_test_scheduler(4, 16);
    }

    #[test]
    fn spawn_failure_restores_capacity_exactly_once() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 4);
        TEST_SPAWN_FAIL_COUNT.store(1, Ordering::Relaxed);

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        #[pyclass]
        struct Echo;
        #[pymethods]
        impl Echo {
            fn __call__(&self, _py: Python<'_>, _req: Py<PyAny>) -> i32 {
                99
            }
        }

        rt.block_on(async {
            let cb = || Python::attach(|py| Py::new(py, Echo).unwrap().into_any());
            let first = dispatch(cb(), Python::attach(|py| py.None())).await;
            assert!(matches!(first, Err(LaneError::SpawnFailed(_))));
            assert_eq!(state().lock().pending_spawns, 0);
            assert_eq!(state().lock().lanes.len(), 0);

            let second = dispatch(cb(), Python::attach(|py| py.None())).await;
            assert_eq!(
                Python::attach(|py| second.unwrap().extract::<i32>(py).unwrap()),
                99
            );
        });

        reset_test_scheduler(4, 16);
    }

    #[test]
    fn shutdown_completes_queued_request_and_request_lane_futures_and_stops_threads() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 8);

        let (started_tx, started_rx) = channel::<()>();
        let release = Arc::new((Mutex::new(false), parking_lot::Condvar::new()));

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        #[pyclass]
        struct Hold {
            started: Sender<()>,
            release: Arc<(Mutex<bool>, parking_lot::Condvar)>,
        }
        #[pymethods]
        impl Hold {
            fn __call__(&self, py: Python<'_>, _req: Py<PyAny>) -> i32 {
                let _ = self.started.send(());
                py.detach(|| {
                    let (lock, cv) = &*self.release;
                    let mut done = lock.lock();
                    while !*done {
                        cv.wait(&mut done);
                    }
                });
                1
            }
        }

        let (queued_req_done, queued_rl_future) = rt.block_on(async {
            let hold = Python::attach(|py| {
                Py::new(
                    py,
                    Hold {
                        started: started_tx.clone(),
                        release: Arc::clone(&release),
                    },
                )
                .unwrap()
                .into_any()
            });
            let running = tokio::spawn(dispatch(
                Python::attach(|py| hold.clone_ref(py)),
                Python::attach(|py| py.None()),
            ));
            started_rx.recv_timeout(Duration::from_secs(5)).unwrap();

            let queued_req = tokio::spawn(dispatch(
                Python::attach(|py| hold.clone_ref(py)),
                Python::attach(|py| py.None()),
            ));

            let rl = RequestLane::new();
            let rl_fut = Python::attach(|py| {
                let f = py.eval(c"lambda: 42", None, None).unwrap().unbind();
                let args = PyTuple::empty(py).unbind();
                rl.submit(py, f, args, None).unwrap()
            });

            let deadline = Instant::now() + Duration::from_secs(5);
            while state().lock().waiting_active < 2 && Instant::now() < deadline {
                std::thread::yield_now();
            }

            // Let running call finish quickly after shutdown starts.
            let rel = Arc::clone(&release);
            let unblocker = std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(20));
                *rel.0.lock() = true;
                rel.1.notify_all();
            });

            let busy = shutdown();
            unblocker.join().unwrap();
            assert_eq!(busy, 0);
            assert!(COORDINATOR.lock().is_none());
            assert!(FAIL_WORKER.lock().is_none());

            let _ = running.await.unwrap();
            let queued_res = queued_req.await.unwrap();
            (queued_res, rl_fut)
        });

        assert!(matches!(queued_req_done, Err(LaneError::Stopped)));
        Python::attach(|py| {
            let fut = queued_rl_future.bind(py);
            assert!(fut.call_method0("done").unwrap().is_truthy().unwrap());
            let exc = fut.call_method0("exception").unwrap();
            assert!(exc.is_instance_of::<PyRuntimeError>());
        });

        reset_test_scheduler(4, 16);
    }

    #[pyclass]
    struct CancelEcho;
    #[pymethods]
    impl CancelEcho {
        fn __call__(&self, _py: Python<'_>, _req: Py<PyAny>) -> i32 {
            0
        }
    }

    fn echo_callable() -> Py<PyAny> {
        Python::attach(|py| Py::new(py, CancelEcho).unwrap().into_any())
    }

    fn none_request() -> Py<PyAny> {
        Python::attach(|py| py.None())
    }

    /// A callable that signals `started` and then blocks until `release` is set,
    /// so a test can hold a lane or let a request start on demand.
    #[pyclass]
    struct Blocker {
        started: Sender<()>,
        release: Arc<(parking_lot::Mutex<bool>, parking_lot::Condvar)>,
    }
    #[pymethods]
    impl Blocker {
        fn __call__(&self, py: Python<'_>, _req: Py<PyAny>) -> i32 {
            let _ = self.started.send(());
            py.detach(|| {
                let (lock, cv) = &*self.release;
                let mut done = lock.lock();
                while !*done {
                    cv.wait(&mut done);
                }
            });
            5
        }
    }

    struct BlockerHandle {
        cb: Py<PyAny>,
        release: Arc<(parking_lot::Mutex<bool>, parking_lot::Condvar)>,
        started: Receiver<()>,
    }

    fn make_blocker() -> BlockerHandle {
        let (started_tx, started_rx) = channel::<()>();
        let release = Arc::new((parking_lot::Mutex::new(false), parking_lot::Condvar::new()));
        let cb = Python::attach(|py| {
            Py::new(
                py,
                Blocker {
                    started: started_tx,
                    release: Arc::clone(&release),
                },
            )
            .unwrap()
            .into_any()
        });
        BlockerHandle {
            cb,
            release,
            started: started_rx,
        }
    }

    fn release_blocker(release: &Arc<(parking_lot::Mutex<bool>, parking_lot::Condvar)>) {
        *release.0.lock() = true;
        release.1.notify_all();
    }

    fn wait_started(rx: &Receiver<()>) {
        rx.recv_timeout(Duration::from_secs(5))
            .expect("blocker should start");
    }

    fn wait_waiting_active(expected: usize) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while state().lock().waiting_active != expected && Instant::now() < deadline {
            std::thread::yield_now();
        }
        assert_eq!(state().lock().waiting_active, expected);
    }

    /// Poll `fut` once so its `RequestCancelGuard` is created and parked on the
    /// result, then drop it. Dropping the pending future runs the guard's `Drop`,
    /// which is what cancels an abandoned/aborted request.
    fn poll_dispatch_once_and_drop(
        fut: impl std::future::Future<Output = Result<Py<PyAny>, LaneError>> + Send + 'static,
    ) {
        use std::task::{Context, Poll};
        let waker = futures_util::task::noop_waker_ref();
        let mut cx = Context::from_waker(waker);
        let mut fut = Box::pin(fut);
        assert!(
            matches!(fut.as_mut().poll(&mut cx), Poll::Pending),
            "dispatch future should park waiting for its result"
        );
        drop(fut);
    }

    #[test]
    fn cancelling_a_claimed_request_does_not_double_decrement_waiting_active() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 16);

        // A holds the single lane so B and C stay queued until A is released.
        let BlockerHandle {
            cb: a_cb,
            release: a_release,
            started: a_started,
        } = make_blocker();
        let _a_fut = dispatch(a_cb, none_request());
        wait_started(&a_started);

        // B will be claimed and run (then blocked); C stays queued behind it.
        let BlockerHandle {
            cb: b_cb,
            release: b_release,
            started: b_started,
        } = make_blocker();
        let fb = dispatch(b_cb, none_request());
        let fc = dispatch(echo_callable(), none_request());
        wait_waiting_active(2);

        // Release A; the coordinator claims B and runs it (now blocked), leaving
        // C queued. waiting_active is 1 (C only) because claiming B removed it once.
        release_blocker(&a_release);
        wait_started(&b_started);
        assert_eq!(
            state().lock().waiting_active,
            1,
            "C remains queued after claiming B"
        );

        // Drop B's pending future without completing it (abandoned request). The
        // guard must not decrement waiting_active again for the already-claimed B;
        // the old code decremented twice and dropped to 0.
        poll_dispatch_once_and_drop(fb);
        assert_eq!(
            state().lock().waiting_active,
            1,
            "claiming then cancelling B must not double-decrement"
        );

        release_blocker(&b_release);
        drop(fc);
        reset_test_scheduler(1, 16);
    }

    #[test]
    fn over_cap_spawn_unblocks_a_saturated_pool() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 64);
        TEST_OVER_CAP_LANES.store(OVER_CAP_LANES, Ordering::Relaxed);

        struct OverCapReset;
        impl Drop for OverCapReset {
            fn drop(&mut self) {
                TEST_OVER_CAP_LANES.store(0, Ordering::Relaxed);
            }
        }
        let _over_cap_reset = OverCapReset;

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        rt.block_on(async {
            // A holds the only lane and blocks it.
            let a = make_blocker();
            let a_fut = dispatch(a.cb, none_request());
            wait_started(&a.started);

            // B waits behind the full pool. The coordinator must spawn a
            // bounded extra lane so B is served instead of stalling behind A.
            let b_fut = dispatch(echo_callable(), none_request());
            let b = tokio::time::timeout(Duration::from_secs(5), b_fut)
                .await
                .expect("over-cap lane should serve the waiter instead of deadlocking")
                .unwrap();
            let value: i32 = Python::attach(|py| b.extract(py).unwrap());
            assert_eq!(value, 0, "B should run on an over-cap lane");

            {
                let guard = state().lock();
                assert!(
                    guard.lanes.len() + guard.pending_spawns <= 1 + OVER_CAP_LANES,
                    "over-cap spawn must stay bounded"
                );
            }

            release_blocker(&a.release);
            a_fut.await.unwrap();
        });

        reset_test_scheduler(4, 16);
    }

    #[test]
    fn cancelling_a_queued_request_decrements_waiting_active_once() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 16);

        // A holds the single lane so B and C stay queued and unclaimed.
        let BlockerHandle {
            cb: a_cb,
            release: a_release,
            started: a_started,
        } = make_blocker();
        let _a_fut = dispatch(a_cb, none_request());
        wait_started(&a_started);

        let fb = dispatch(echo_callable(), none_request());
        let fc = dispatch(echo_callable(), none_request());
        wait_waiting_active(2);

        // Drop B's pending future while it is still queued (not claimed). The guard
        // must decrement exactly once, leaving C active. This guards against
        // over-fixing the claim path.
        poll_dispatch_once_and_drop(fb);
        assert_eq!(
            state().lock().waiting_active,
            1,
            "C remains active after cancelling queued B"
        );

        release_blocker(&a_release);
        drop(fc);
        reset_test_scheduler(1, 16);
    }

    #[test]
    fn dropping_an_unpolled_queued_future_frees_its_slot() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        // One lane and two waiter slots: A runs, B queues, then C must fit.
        reset_test_scheduler(1, 2);

        let BlockerHandle {
            cb: a_cb,
            release: a_release,
            started: a_started,
        } = make_blocker();
        let _a_fut = dispatch(a_cb, none_request());
        wait_started(&a_started);

        // B and C are queued and never polled. Dropping B's future without
        // polling it must still arm the guard and decrement waiting_active.
        let fb = dispatch(echo_callable(), none_request());
        let fc = dispatch(echo_callable(), none_request());
        wait_waiting_active(2);
        drop(fb);
        assert_eq!(
            state().lock().waiting_active,
            1,
            "abandoning an unpolled queued future must free its slot"
        );

        // D is admitted; without the fix the cap would reject it.
        let fd = dispatch(echo_callable(), none_request());
        wait_waiting_active(2);

        release_blocker(&a_release);
        drop(fc);
        drop(fd);
        reset_test_scheduler(1, 16);
    }

    #[test]
    fn cancelling_a_claimed_lane_reservation_does_not_decrement_twice() {
        Python::initialize();
        let _globals = GLOBALS.lock();
        reset_test_scheduler(1, 16);

        let lane = RequestLane::new();
        let future = Python::attach(|py| {
            let args: Py<PyTuple> = PyTuple::new(py, std::iter::empty::<Py<PyAny>>())
                .unwrap()
                .into();
            lane.submit(py, echo_callable(), args, None)
        });
        assert!(future.is_ok(), "submit should queue the call");
        wait_waiting_active(1);

        // The coordinator claims the reservation: it leaves the queue and the
        // count is removed. Do not deliver it, then cancel before delivery.
        let mut guard = state().lock();
        let claimed = pop_next_eligible_waiter(&mut guard);
        drop(guard);
        assert!(claimed.is_some(), "reservation should be claimable");
        drop(claimed);

        // Cancelling after the claim must not remove the count a second time.
        assert!(lane.cancel_waiting());
        assert_eq!(
            state().lock().waiting_active,
            0,
            "cancel after claim must not double-decrement waiting_active"
        );
        drop(future);
        reset_test_scheduler(1, 16);
    }

    #[test]
    fn idle_time_uses_a_valid_value() {
        assert_eq!(
            parse_idle_time(Some("1.5")),
            Ok(Duration::from_millis(1500))
        );
    }

    #[test]
    fn idle_time_defaults_when_unset_or_empty() {
        let default = Duration::from_secs_f64(DEFAULT_IDLE_SECONDS);
        assert_eq!(parse_idle_time(None), Ok(default));
        assert_eq!(parse_idle_time(Some("")), Ok(default));
    }

    #[test]
    fn idle_time_rejects_an_invalid_value() {
        for raw in ["1e100", "inf", "nan", "0", "-1", "soon"] {
            assert_eq!(
                parse_idle_time(Some(raw)),
                Err(format!(
                    "DJANGO_BOLT_LANE_IDLE_SECONDS must be a number more than 0, got '{raw}'."
                )),
                "{raw}"
            );
        }
    }

    #[test]
    fn max_lanes_rejects_invalid_values() {
        for raw in ["0", "-1", "many"] {
            assert!(parse_positive_usize("DJANGO_BOLT_MAX_LANES", Some(raw)).is_err());
        }
        assert_eq!(
            parse_positive_usize("DJANGO_BOLT_MAX_LANES", Some("4")),
            Ok(Some(4))
        );
        assert_eq!(
            parse_positive_usize("DJANGO_BOLT_MAX_LANES", None),
            Ok(None)
        );
    }
}
