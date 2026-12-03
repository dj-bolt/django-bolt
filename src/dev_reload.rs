use notify::event::ModifyKind;
use notify::{Config, Event, EventKind, PollWatcher, RecommendedWatcher, RecursiveMode, Watcher};
use pyo3::prelude::*;
use std::collections::HashSet;
use std::io::IsTerminal;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const WORKER_STOP_TIMEOUT_RELOAD: Duration = Duration::from_millis(100);
const WORKER_STOP_TIMEOUT_SHUTDOWN: Duration = Duration::from_millis(1200);
// Unix uses the poll interval in `wait_for_child_exit`. The tests keep it too.
#[cfg_attr(not(unix), allow(dead_code))]
const CHILD_EXIT_POLL_INTERVAL: Duration = Duration::from_millis(10);
/// Minimal ANSI painter for supervisor log lines; no-op when stderr is not a
/// terminal, `NO_COLOR` is set, or `TERM=dumb` (matching the Python banner).
struct Paint {
    enabled: bool,
}

impl Paint {
    fn detect() -> Self {
        Self {
            enabled: color_enabled(
                std::io::stderr().is_terminal(),
                std::env::var_os("NO_COLOR").is_some(),
                std::env::var("TERM").ok().as_deref(),
            ),
        }
    }

    fn wrap(&self, code: &str, text: &str) -> String {
        if self.enabled {
            format!("\x1b[{}m{}\x1b[0m", code, text)
        } else {
            text.to_string()
        }
    }

    fn dim(&self, text: &str) -> String {
        self.wrap("2", text)
    }

    fn cyan(&self, text: &str) -> String {
        self.wrap("36", text)
    }

    fn green(&self, text: &str) -> String {
        self.wrap("32", text)
    }

    fn yellow(&self, text: &str) -> String {
        self.wrap("33", text)
    }

    fn red(&self, text: &str) -> String {
        self.wrap("31", text)
    }

    /// `HH:MM:SS [bolt] <body>` — Vite-style timestamped supervisor line.
    fn log(&self, body: &str) {
        let timestamp = chrono::Local::now().format("%H:%M:%S");
        eprintln!(
            "  {} {} {}",
            self.dim(&timestamp.to_string()),
            self.cyan("[bolt]"),
            body
        );
    }
}

/// True when the log lines of the supervisor get colors: stderr is a terminal,
/// `NO_COLOR` is not set and `TERM` is not `dumb`.
fn color_enabled(is_terminal: bool, no_color: bool, term: Option<&str>) -> bool {
    is_terminal && !no_color && term != Some("dumb")
}

/// Render a path relative to the current directory when possible; developers
/// read `testproject/api.py` faster than an absolute path.
fn display_path(path: &Path) -> String {
    std::env::current_dir()
        .ok()
        .and_then(|cwd| path.strip_prefix(&cwd).ok())
        .unwrap_or(path)
        .display()
        .to_string()
}

#[derive(Debug, Clone)]
struct ReloadFilter {
    ignore_dir_names: HashSet<String>,
    ignore_paths: Vec<PathBuf>,
}

impl ReloadFilter {
    fn new(ignore_dir_names: Vec<String>, ignore_paths: Vec<String>) -> Self {
        Self {
            ignore_dir_names: ignore_dir_names.into_iter().collect(),
            ignore_paths: ignore_paths
                .into_iter()
                .map(|path| normalize_path(PathBuf::from(path)))
                .collect(),
        }
    }

    fn is_relevant(&self, path: &Path) -> bool {
        !self.is_ignored(path) && !is_temporary_path(path) && has_relevant_extension(path)
    }

    fn is_ignored(&self, path: &Path) -> bool {
        let path = normalize_path(path.to_path_buf());

        if self
            .ignore_paths
            .iter()
            .any(|prefix| path.starts_with(prefix))
        {
            return true;
        }

        path.components().any(|component| match component {
            std::path::Component::Normal(name) => self
                .ignore_dir_names
                .contains(name.to_string_lossy().as_ref()),
            _ => false,
        })
    }
}

fn normalize_path(path: PathBuf) -> PathBuf {
    if path.is_absolute() {
        path
    } else if let Ok(cwd) = std::env::current_dir() {
        cwd.join(path)
    } else {
        path
    }
}

fn is_temporary_path(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|name| name.to_str()) else {
        return false;
    };

    name.ends_with('~')
        || name.ends_with(".swp")
        || name.ends_with(".swo")
        || name.ends_with(".swx")
        || name.ends_with(".tmp")
        || name == "4913"
        || name.starts_with(".#")
        || (name.starts_with('#') && name.ends_with('#'))
}

fn has_relevant_extension(path: &Path) -> bool {
    matches!(
        path.extension().and_then(|extension| extension.to_str()),
        Some("py" | "html")
    )
}

/// The first relevant path in the event. An access is not a change.
fn named_relevant_path(event: &Event, filter: &ReloadFilter) -> Option<PathBuf> {
    if matches!(event.kind, EventKind::Access(_)) {
        return None;
    }

    event
        .paths
        .iter()
        .find(|path| filter.is_relevant(path))
        .cloned()
}

fn first_relevant_path(event: &Event, filter: &ReloadFilter) -> Option<PathBuf> {
    if let Some(path) = named_relevant_path(event, filter) {
        return Some(path);
    }

    // The watch on a new directory starts after its create event. A file
    // written before that sends no event, so look in the new directory. A
    // directory moved into the tree sends one rename event and none for its
    // files, so look in it too.
    new_directories(event, filter).find_map(|path| first_relevant_file_in(path, filter))
}

/// The directories that a create or rename event adds to the tree.
fn new_directories<'a>(
    event: &'a Event,
    filter: &'a ReloadFilter,
) -> impl Iterator<Item = &'a PathBuf> {
    let adds = matches!(
        event.kind,
        EventKind::Create(_) | EventKind::Modify(ModifyKind::Name(_))
    );
    // read_dir follows a symbolic link, so look only in a real directory.
    event.paths.iter().filter(move |path| {
        adds && !filter.is_ignored(path) && path.symlink_metadata().is_ok_and(|meta| meta.is_dir())
    })
}

/// The first relevant file in `dir` or its subdirectories. None when `dir` is
/// not a directory. Symbolic links in `dir` are not followed.
///
/// A directory that cannot be read can hold a relevant file, so it gives
/// itself: a reload is better than a change that is never seen.
fn first_relevant_file_in(dir: &Path, filter: &ReloadFilter) -> Option<PathBuf> {
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        // A file, or the old path of a rename: there is no directory to scan.
        Err(err)
            if matches!(
                err.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
            ) =>
        {
            return None;
        }
        Err(_) => return Some(dir.to_path_buf()),
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if filter.is_ignored(&path) {
            continue;
        }
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        if file_type.is_dir() {
            if let Some(found) = first_relevant_file_in(&path, filter) {
                return Some(found);
            }
        } else if filter.is_relevant(&path) {
            return Some(path);
        }
    }
    None
}

fn py_runtime_error(message: impl Into<String>) -> PyErr {
    pyo3::exceptions::PyRuntimeError::new_err(message.into())
}

// Keep in sync with _ENV_DEV_WORKER / _ENV_DEV_RELOAD_COUNT /
// _ENV_DEV_SPAWN_MS in runbolt.py
fn spawn_worker(command: &[String], reload_count: u64) -> PyResult<Child> {
    let Some(program) = command.first() else {
        return Err(py_runtime_error("Dev worker command cannot be empty"));
    };

    let mut child = Command::new(program);
    for arg in &command[1..] {
        child.arg(arg);
    }

    // Spawn timestamp lets the worker print an honest "ready in N ms" that
    // includes interpreter startup and django.setup(), not just route setup.
    let spawn_unix_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_millis().to_string())
        .unwrap_or_default();

    child
        .env("DJANGO_BOLT_DEV_WORKER", "1")
        .env("DJANGO_BOLT_DEV_RELOAD_COUNT", reload_count.to_string())
        .env("DJANGO_BOLT_DEV_SPAWN_UNIX_MS", spawn_unix_ms)
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit());

    child.spawn().map_err(|err| {
        py_runtime_error(format!("Failed to start dev worker '{}': {}", program, err))
    })
}

// Unix calls this from `stop_worker`. The tests keep it on every platform.
#[cfg_attr(not(unix), allow(dead_code))]
fn wait_for_child_exit(
    child: &mut Child,
    timeout: Duration,
) -> std::io::Result<Option<std::process::ExitStatus>> {
    let deadline = Instant::now() + timeout;

    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(Some(status));
        }

        if Instant::now() >= deadline {
            return Ok(None);
        }

        std::thread::sleep(CHILD_EXIT_POLL_INTERVAL);
    }
}

/// True when the process ignores SIGHUP, as under `nohup`.
#[cfg(unix)]
fn sighup_is_ignored() -> bool {
    // SAFETY: a null new action only reads the current action into `current`.
    unsafe {
        let mut current: libc::sigaction = std::mem::zeroed();
        libc::sigaction(libc::SIGHUP, std::ptr::null(), &mut current) == 0
            && current.sa_sigaction == libc::SIG_IGN
    }
}

fn stop_worker(worker: &mut Option<Child>, timeout: Duration) -> PyResult<()> {
    let Some(child) = worker.as_mut() else {
        return Ok(());
    };
    // Unix waits `timeout` before it sends SIGKILL. Windows kills at once.
    #[cfg(not(unix))]
    let _ = timeout;

    #[cfg(unix)]
    {
        let pid = child.id() as i32;

        unsafe {
            libc::kill(pid, libc::SIGTERM);
        }

        if wait_for_child_exit(child, timeout)
            .map_err(|err| py_runtime_error(format!("Failed while stopping dev worker: {}", err)))?
            .is_none()
        {
            unsafe {
                libc::kill(pid, libc::SIGKILL);
            }
            child
                .wait()
                .map_err(|err| py_runtime_error(format!("Failed to kill dev worker: {}", err)))?;
        }
    }

    #[cfg(not(unix))]
    {
        child
            .kill()
            .map_err(|err| py_runtime_error(format!("Failed to stop dev worker: {}", err)))?;
        child
            .wait()
            .map_err(|err| py_runtime_error(format!("Failed to wait for dev worker: {}", err)))?;
    }

    *worker = None;
    Ok(())
}

/// Whether a watcher error differs from the last one logged, and remember it.
///
/// A poll watcher reports the same error, such as an unreadable directory, on
/// each scan. The supervisor logs it once, and again when the error changes.
fn is_new_watch_error(last: &mut Option<String>, err: &str) -> bool {
    if last.as_deref() == Some(err) {
        return false;
    }
    *last = Some(err.to_string());
    true
}

/// Why the file watcher gave no change.
#[derive(Debug, PartialEq, Eq)]
enum WatchError {
    /// notify reported an error. The watcher still runs.
    Notify(String),
    /// The watcher stopped. No change can arrive again, so no reload can happen.
    Disconnected,
}

fn recv_change(
    rx: &Receiver<notify::Result<Event>>,
    filter: &ReloadFilter,
    debounce: Duration,
    recv_timeout: Duration,
) -> Result<Option<PathBuf>, WatchError> {
    match rx.recv_timeout(recv_timeout) {
        Ok(Ok(event)) => {
            let found = first_relevant_path(&event, filter).or_else(|| {
                // notify adds the watch on a new directory after it sends the
                // event. A file written after the scan and before the watch
                // sends no event. Look again when the watch is surely there.
                new_directories(&event, filter).next()?;
                thread::sleep(debounce);
                first_relevant_path(&event, filter)
            });
            let Some(mut changed_path) = found else {
                return Ok(None);
            };

            let deadline = Instant::now() + debounce;
            while Instant::now() < deadline {
                match rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
                    Ok(Ok(next_event)) => {
                        // The reload is already due. This path is only for the
                        // log, so do not look in a new directory again.
                        if let Some(next_path) = named_relevant_path(&next_event, filter) {
                            changed_path = next_path;
                        }
                    }
                    Ok(Err(err)) => return Err(WatchError::Notify(err.to_string())),
                    Err(RecvTimeoutError::Timeout) => break,
                    Err(RecvTimeoutError::Disconnected) => break,
                }
            }

            Ok(Some(changed_path))
        }
        Ok(Err(err)) => Err(WatchError::Notify(err.to_string())),
        Err(RecvTimeoutError::Timeout) => Ok(None),
        Err(RecvTimeoutError::Disconnected) => Err(WatchError::Disconnected),
    }
}

fn format_exit_status(status: std::process::ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("exit code {}", code),
        None => "terminated by signal".to_string(),
    }
}

/// Exit code to propagate when a worker exit is terminal, or `None` when the
/// supervisor should keep watching for changes.
///
/// A worker that dies *after* a reload usually died on the edit the developer
/// is still making (SyntaxError, bad import), so the session must survive: the
/// next save fixes it. A worker that fails on its very first start died on
/// something no file change can fix — the port is taken, settings are broken,
/// migrations are missing — so waiting there would leave a live-looking
/// supervisor that never serves and a zero exit status. Propagate instead,
/// matching `runserver`, where only Django's reload signal (exit code 3)
/// respawns and every other code exits.
///
/// Signal-terminated first starts stay non-terminal: Ctrl-C before the Rust
/// server installs its own handlers kills the worker by SIGINT, and that must
/// not be reported as a startup failure.
fn terminal_worker_exit_code(status: std::process::ExitStatus, reload_count: u64) -> Option<i32> {
    if reload_count > 0 {
        return None;
    }

    match status.code() {
        Some(0) | None => None,
        Some(code) => Some(code),
    }
}

fn run_dev_reloader_inner(
    command: Vec<String>,
    watch_paths: Vec<String>,
    ignore_dir_names: Vec<String>,
    ignore_paths: Vec<String>,
    debounce_ms: u64,
    force_polling: bool,
) -> PyResult<i32> {
    if watch_paths.is_empty() {
        return Err(py_runtime_error(
            "At least one watch path is required for dev reload",
        ));
    }

    let filter = ReloadFilter::new(ignore_dir_names, ignore_paths);
    let debounce = Duration::from_millis(debounce_ms.max(50));
    let recv_timeout = Duration::from_millis(200);
    let shutdown = Arc::new(AtomicBool::new(false));
    let shutdown_flag = shutdown.clone();

    // `nohup` starts the process with SIGHUP ignored. The handler below
    // replaces that setting, so read it first.
    #[cfg(unix)]
    let keep_sighup_ignored = sighup_is_ignored();

    // SIGINT, SIGTERM and SIGHUP (the ctrlc `termination` feature) stop the
    // worker first. If SIGTERM killed only the supervisor, the worker would
    // keep the port.
    ctrlc::set_handler(move || {
        shutdown_flag.store(true, Ordering::SeqCst);
    })
    .map_err(|err| {
        py_runtime_error(format!(
            "Failed to install dev reload signal handler: {}",
            err
        ))
    })?;

    // Ignore SIGHUP again. The worker keeps SIG_IGN across exec, so both
    // processes continue when the terminal closes.
    #[cfg(unix)]
    if keep_sighup_ignored {
        // SAFETY: SIG_IGN for a valid signal number installs no Rust code.
        if unsafe { libc::signal(libc::SIGHUP, libc::SIG_IGN) } == libc::SIG_ERR {
            return Err(py_runtime_error(format!(
                "Failed to keep SIGHUP ignored for dev reload: {}",
                std::io::Error::last_os_error()
            )));
        }
    }

    let (tx, rx) = mpsc::channel();

    // PollWatcher uses os.stat() polling instead of OS file events. This is
    // needed inside Docker containers bind-mounted from a Windows host, where
    // inotify never sees changes made on the host side.
    let mut watcher: Box<dyn Watcher> = if force_polling {
        Box::new(
            PollWatcher::new(
                move |result| {
                    let _ = tx.send(result);
                },
                Config::default().with_poll_interval(Duration::from_millis(500)),
            )
            .map_err(|err| {
                py_runtime_error(format!("Failed to initialize poll watcher: {}", err))
            })?,
        )
    } else {
        Box::new(
            RecommendedWatcher::new(
                move |result| {
                    let _ = tx.send(result);
                },
                Config::default(),
            )
            .map_err(|err| {
                py_runtime_error(format!("Failed to initialize dev reload watcher: {}", err))
            })?,
        )
    };

    let paint = Paint::detect();

    if force_polling {
        paint.log(&paint.dim("watching via stat() polling (interval 500ms)"));
    }

    let mut watched = 0usize;
    for path in watch_paths {
        let watch_path = PathBuf::from(path);
        if !watch_path.exists() {
            continue;
        }

        watcher
            .watch(&watch_path, RecursiveMode::Recursive)
            .map_err(|err| {
                py_runtime_error(format!(
                    "Failed to watch '{}': {}",
                    watch_path.display(),
                    err
                ))
            })?;
        watched += 1;
    }

    if watched == 0 {
        return Err(py_runtime_error(
            "No valid watch paths were found for dev reload",
        ));
    }

    supervise(
        &command,
        &rx,
        &filter,
        debounce,
        recv_timeout,
        &shutdown,
        &paint,
    )
}

/// The supervisor loop. Start the worker, start a new one after each change,
/// and return the exit code of the session.
///
/// `rx` gives the events of the file watcher. `shutdown` is the flag that the
/// signal handler sets.
fn supervise(
    command: &[String],
    rx: &Receiver<notify::Result<Event>>,
    filter: &ReloadFilter,
    debounce: Duration,
    recv_timeout: Duration,
    shutdown: &AtomicBool,
    paint: &Paint,
) -> PyResult<i32> {
    let mut reload_count = 0u64;
    // None while the worker is dead and the supervisor waits for a change.
    let mut worker = Some(spawn_worker(command, reload_count)?);
    // The last watcher error logged, so a repeated error is logged once.
    let mut last_watch_error: Option<String> = None;

    loop {
        if shutdown.load(Ordering::SeqCst) {
            stop_worker(&mut worker, WORKER_STOP_TIMEOUT_SHUTDOWN)?;
            return Ok(0);
        }

        if let Some(child) = worker.as_mut()
            && let Some(status) = child
                .try_wait()
                .map_err(|err| py_runtime_error(format!("Failed to poll dev worker: {}", err)))?
        {
            let exit_detail = format_exit_status(status);
            worker = None;

            if !shutdown.load(Ordering::SeqCst)
                && let Some(code) = terminal_worker_exit_code(status, reload_count)
            {
                paint.log(&paint.red(&format!(
                    "server failed to start ({}); a startup failure cannot be \
                             fixed by editing a file, exiting",
                    exit_detail
                )));
                return Ok(code);
            }

            paint.log(&paint.yellow(&format!(
                "server exited with {}. Waiting for changes...",
                exit_detail
            )));
        }

        match recv_change(rx, filter, debounce, recv_timeout) {
            Ok(Some(changed_path)) => {
                // After a reload, a watcher error that comes back is news again.
                last_watch_error = None;
                paint.log(&format!(
                    "{} {}",
                    paint.green("reloading"),
                    display_path(&changed_path)
                ));
                reload_count += 1;
                stop_worker(&mut worker, WORKER_STOP_TIMEOUT_RELOAD)?;
                worker = Some(spawn_worker(command, reload_count)?);
            }
            Ok(None) => {}
            Err(_) if shutdown.load(Ordering::SeqCst) => {
                stop_worker(&mut worker, WORKER_STOP_TIMEOUT_SHUTDOWN)?;
                return Ok(0);
            }
            Err(WatchError::Notify(err)) => {
                if is_new_watch_error(&mut last_watch_error, &err) {
                    paint.log(&paint.yellow(&format!("watcher error: {}", err)));
                }
            }
            Err(WatchError::Disconnected) => {
                // Without a watcher, the session cannot reload. Do not wait with no end.
                paint.log(
                    &paint.red("file watcher stopped; changes cannot reload the server, exiting"),
                );
                stop_worker(&mut worker, WORKER_STOP_TIMEOUT_SHUTDOWN)?;
                return Ok(1);
            }
        }
    }
}

#[pyfunction]
pub fn run_dev_reloader(
    py: Python<'_>,
    command: Vec<String>,
    watch_paths: Vec<String>,
    ignore_dir_names: Vec<String>,
    ignore_paths: Vec<String>,
    debounce_ms: Option<u64>,
    force_polling: Option<bool>,
) -> PyResult<i32> {
    py.detach(|| {
        run_dev_reloader_inner(
            command,
            watch_paths,
            ignore_dir_names,
            ignore_paths,
            debounce_ms.unwrap_or(125),
            force_polling.unwrap_or(false),
        )
    })
}

#[cfg(test)]
mod tests {
    use super::{
        Paint, ReloadFilter, WatchError, color_enabled, display_path, first_relevant_file_in,
        first_relevant_path, format_exit_status, is_new_watch_error, is_temporary_path,
        recv_change, terminal_worker_exit_code, wait_for_child_exit,
    };
    use notify::{
        Event, EventKind,
        event::{CreateKind, DataChange, ModifyKind, RenameMode},
    };
    use std::path::PathBuf;
    use std::process::{Command, ExitStatus};
    use std::sync::mpsc;
    use std::thread;
    use std::time::{Duration, Instant};

    fn exit_status(code: i32) -> ExitStatus {
        Command::new("sh")
            .arg("-c")
            .arg(format!("exit {}", code))
            .status()
            .expect("failed to run sh for a real ExitStatus")
    }

    #[test]
    fn failed_first_start_propagates_its_exit_code() {
        // Port already in use, broken settings: nothing an edit can fix, so the
        // supervisor must exit instead of waiting for changes forever.
        assert_eq!(terminal_worker_exit_code(exit_status(1), 0), Some(1));
        assert_eq!(terminal_worker_exit_code(exit_status(2), 0), Some(2));
    }

    #[test]
    fn crash_after_a_reload_keeps_the_session_alive() {
        // The developer saved a broken file; the next save must be able to fix it.
        assert_eq!(terminal_worker_exit_code(exit_status(1), 1), None);
        assert_eq!(terminal_worker_exit_code(exit_status(1), 7), None);
    }

    #[test]
    fn clean_first_exit_is_not_a_startup_failure() {
        assert_eq!(terminal_worker_exit_code(exit_status(0), 0), None);
    }

    #[cfg(unix)]
    #[test]
    fn signal_terminated_first_start_is_not_a_startup_failure() {
        // Ctrl-C before the Rust server installs its handlers kills the worker
        // by SIGINT; that is a shutdown, not a failed start.
        use std::os::unix::process::ExitStatusExt;

        assert_eq!(
            terminal_worker_exit_code(ExitStatus::from_raw(libc::SIGINT), 0),
            None
        );
    }

    #[test]
    fn ignores_paths_inside_ignored_directories() {
        let filter = ReloadFilter::new(vec!["target".to_string()], vec![]);
        assert!(!filter.is_relevant(&PathBuf::from("/tmp/project/target/output.txt")));
        assert!(filter.is_relevant(&PathBuf::from("/tmp/project/src/app.py")));
    }

    #[test]
    fn temporary_editor_files_do_not_trigger_reload() {
        assert!(is_temporary_path(&PathBuf::from(
            "/tmp/project/main.py.swp"
        )));
        assert!(is_temporary_path(&PathBuf::from("/tmp/project/.#main.py")));
        assert!(!is_temporary_path(&PathBuf::from("/tmp/project/main.py")));
    }

    #[test]
    fn each_temporary_file_pattern_does_not_trigger_reload() {
        let project = PathBuf::from("/tmp/project");
        for name in [
            "main.py~",
            "main.py.swp",
            "main.py.swo",
            "main.py.swx",
            "main.py.tmp",
            "4913",
            ".#main.py",
            "#main.py#",
        ] {
            assert!(is_temporary_path(&project.join(name)), "{name}");
        }
        // A `#` at only one end is a normal name.
        for name in ["main.py", "#main.py", "main.py#", "49130"] {
            assert!(!is_temporary_path(&project.join(name)), "{name}");
        }
    }

    #[test]
    fn ignores_access_only_events() {
        let filter = ReloadFilter::new(vec![], vec![]);
        let event = Event {
            kind: EventKind::Access(notify::event::AccessKind::Close(
                notify::event::AccessMode::Read,
            )),
            paths: vec![PathBuf::from("/tmp/project/main.py")],
            attrs: Default::default(),
        };

        assert!(first_relevant_path(&event, &filter).is_none());
    }

    #[test]
    fn returns_first_relevant_path_for_change_events() {
        let filter = ReloadFilter::new(vec!["__pycache__".to_string()], vec![]);
        let event = Event {
            kind: EventKind::Create(CreateKind::File),
            paths: vec![
                PathBuf::from("/tmp/project/__pycache__/main.pyc"),
                PathBuf::from("/tmp/project/main.py"),
            ],
            attrs: Default::default(),
        };

        assert_eq!(
            first_relevant_path(&event, &filter),
            Some(PathBuf::from("/tmp/project/main.py"))
        );
    }

    /// A new directory in the system temporary directory, removed on drop.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(name: &str) -> Self {
            let path =
                std::env::temp_dir().join(format!("bolt-reload-{}-{}", name, std::process::id()));
            let _ = std::fs::remove_dir_all(&path);
            std::fs::create_dir_all(&path).unwrap();
            Self(path)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn create_folder_event(path: PathBuf) -> Event {
        Event {
            kind: EventKind::Create(CreateKind::Folder),
            paths: vec![path],
            attrs: Default::default(),
        }
    }

    #[test]
    fn new_directory_with_a_file_written_before_its_watch_triggers_reload() {
        // The file came before the watch on the new directory, so only the
        // event for the directory arrives.
        let root = TempDir::new("new-dir");
        let package = root.0.join("newfeature");
        std::fs::create_dir_all(package.join("nested")).unwrap();
        std::fs::write(package.join("nested").join("helpers.py"), "VALUE = 1\n").unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);

        assert_eq!(
            first_relevant_path(&create_folder_event(package.clone()), &filter),
            Some(package.join("nested").join("helpers.py"))
        );
    }

    #[test]
    fn new_directory_with_a_file_written_after_its_scan_triggers_reload() {
        // notify sends the event for a new directory before it adds the watch
        // on it. A file written in that gap sends no event, and the scan on
        // the event can come before the file.
        let root = TempDir::new("late-file");
        let package = root.0.join("newfeature");
        std::fs::create_dir_all(&package).unwrap();
        let file = package.join("helpers.py");
        let filter = ReloadFilter::new(vec![], vec![]);
        let (tx, rx) = mpsc::channel();
        tx.send(Ok(create_folder_event(package.clone()))).unwrap();
        let writer = {
            let file = file.clone();
            thread::spawn(move || {
                thread::sleep(Duration::from_millis(50));
                std::fs::write(file, "VALUE = 1\n").unwrap();
            })
        };

        let changed = recv_change(
            &rx,
            &filter,
            Duration::from_millis(500),
            Duration::from_millis(10),
        );
        writer.join().unwrap();

        assert_eq!(changed, Ok(Some(file)));
        drop(tx);
    }

    #[test]
    fn directory_moved_into_the_tree_with_a_file_triggers_reload() {
        // A move sends one rename event for the directory, and none for its files.
        let root = TempDir::new("moved-dir");
        let package = root.0.join("generated");
        std::fs::create_dir_all(&package).unwrap();
        std::fs::write(package.join("models.py"), "VALUE = 1\n").unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);
        let event = Event {
            kind: EventKind::Modify(ModifyKind::Name(RenameMode::To)),
            paths: vec![package.clone()],
            attrs: Default::default(),
        };

        assert_eq!(
            first_relevant_path(&event, &filter),
            Some(package.join("models.py"))
        );
    }

    #[test]
    fn directory_renamed_within_the_tree_triggers_reload() {
        // A rename inside the watched tree gives the old path, then the new one.
        // The old path is gone, so only the new one has files to find.
        let root = TempDir::new("renamed-dir");
        let package = root.0.join("renamed");
        std::fs::create_dir_all(&package).unwrap();
        std::fs::write(package.join("views.py"), "VALUE = 1\n").unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);
        let event = Event {
            kind: EventKind::Modify(ModifyKind::Name(RenameMode::Both)),
            paths: vec![root.0.join("original"), package.clone()],
            attrs: Default::default(),
        };

        assert_eq!(
            first_relevant_path(&event, &filter),
            Some(package.join("views.py"))
        );
    }

    #[cfg(unix)]
    #[test]
    fn new_directory_that_cannot_be_read_triggers_reload() {
        // A directory that cannot be scanned can hold a relevant file. Reload,
        // and do not wait for an event that may never come.
        use std::os::unix::fs::PermissionsExt;

        let root = TempDir::new("unreadable-dir");
        let package = root.0.join("private");
        std::fs::create_dir_all(&package).unwrap();
        std::fs::write(package.join("models.py"), "VALUE = 1\n").unwrap();
        std::fs::set_permissions(&package, std::fs::Permissions::from_mode(0o000)).unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);

        let found = first_relevant_path(&create_folder_event(package.clone()), &filter);
        std::fs::set_permissions(&package, std::fs::Permissions::from_mode(0o755)).unwrap();

        // root can read the directory, and then finds the file in it.
        assert!(
            matches!(&found, Some(path) if path.starts_with(&package)),
            "{found:?}"
        );
    }

    #[test]
    fn new_directory_without_a_relevant_file_does_not_trigger_reload() {
        let root = TempDir::new("no-relevant");
        let package = root.0.join("assets");
        std::fs::create_dir_all(package.join("__pycache__")).unwrap();
        std::fs::write(package.join("app.css"), "body {}\n").unwrap();
        std::fs::write(package.join("__pycache__").join("main.py"), "").unwrap();
        let filter = ReloadFilter::new(vec!["__pycache__".to_string()], vec![]);

        assert!(first_relevant_path(&create_folder_event(package), &filter).is_none());
    }

    #[cfg(unix)]
    #[test]
    fn new_symbolic_link_to_a_directory_does_not_trigger_reload() {
        // The scan does not follow symbolic links, also not the new path itself.
        let root = TempDir::new("symlink");
        let outside = root.0.join("outside");
        std::fs::create_dir_all(&outside).unwrap();
        std::fs::write(outside.join("lib.py"), "VALUE = 1\n").unwrap();
        let link = root.0.join("linked");
        std::os::unix::fs::symlink(&outside, &link).unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);
        // inotify reports a new symbolic link as a new file.
        let event = Event {
            kind: EventKind::Create(CreateKind::File),
            paths: vec![link],
            attrs: Default::default(),
        };

        assert!(first_relevant_path(&event, &filter).is_none());
    }

    #[test]
    fn ignores_non_python_and_non_html_files() {
        let filter = ReloadFilter::new(vec![], vec![]);
        assert!(filter.is_relevant(&PathBuf::from("/tmp/project/main.py")));
        assert!(filter.is_relevant(&PathBuf::from("/tmp/project/templates/index.html")));
        assert!(!filter.is_relevant(&PathBuf::from("/tmp/project/runtime.log")));
        assert!(!filter.is_relevant(&PathBuf::from("/tmp/project/static/app.css")));
    }

    #[test]
    fn a_path_that_is_not_a_directory_has_no_file_to_find() {
        // A new path that is gone or is a file has nothing to scan. Only a
        // directory that cannot be read gives itself.
        let root = TempDir::new("not-a-dir");
        let file = root.0.join("app.py");
        std::fs::write(&file, "VALUE = 1\n").unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);

        assert_eq!(first_relevant_file_in(&root.0.join("gone"), &filter), None);
        assert_eq!(first_relevant_file_in(&file, &filter), None);
    }

    /// root can read a directory with no permission bits. A link to itself
    /// gives an error for each user, and that error is not "no directory".
    #[cfg(unix)]
    #[test]
    fn a_path_with_another_read_error_triggers_reload() {
        let root = TempDir::new("link-loop");
        let link = root.0.join("loop");
        std::os::unix::fs::symlink(&link, &link).unwrap();
        let filter = ReloadFilter::new(vec![], vec![]);

        assert_eq!(first_relevant_file_in(&link, &filter), Some(link.clone()));
    }

    fn modify_event(path: &str) -> Event {
        Event {
            kind: EventKind::Modify(ModifyKind::Data(DataChange::Content)),
            paths: vec![PathBuf::from(path)],
            attrs: Default::default(),
        }
    }

    #[test]
    fn a_repeated_watcher_error_is_logged_once_until_it_changes() {
        let mut last = None;

        assert!(is_new_watch_error(
            &mut last,
            "permission denied about /srv"
        ));
        // A poll watcher reports the same error on each scan.
        assert!(!is_new_watch_error(
            &mut last,
            "permission denied about /srv"
        ));
        assert!(is_new_watch_error(&mut last, "no space left"));
        // A reload clears the last error, so the next one shows again.
        last = None;
        assert!(is_new_watch_error(&mut last, "no space left"));
    }

    #[test]
    fn a_disconnected_watcher_is_reported_apart_from_a_notify_error() {
        let filter = ReloadFilter::new(vec![], vec![]);
        let timeout = Duration::from_millis(10);
        let debounce = Duration::from_millis(50);

        let (tx, rx) = mpsc::channel();
        tx.send(Err(notify::Error::generic("inotify watch limit")))
            .unwrap();
        assert_eq!(
            recv_change(&rx, &filter, debounce, timeout),
            Err(WatchError::Notify("inotify watch limit".to_string()))
        );

        drop(tx);
        assert_eq!(
            recv_change(&rx, &filter, debounce, timeout),
            Err(WatchError::Disconnected)
        );
    }

    #[test]
    fn changes_within_the_debounce_give_one_reload_for_the_last_path() {
        let filter = ReloadFilter::new(vec![], vec![]);
        let (tx, rx) = mpsc::channel();
        tx.send(Ok(modify_event("/tmp/project/models.py"))).unwrap();
        tx.send(Ok(modify_event("/tmp/project/views.py"))).unwrap();
        let debounce = Duration::from_millis(200);
        let timeout = Duration::from_millis(10);

        assert_eq!(
            recv_change(&rx, &filter, debounce, timeout),
            Ok(Some(PathBuf::from("/tmp/project/views.py")))
        );
        // The first reload took the second event.
        assert_eq!(recv_change(&rx, &filter, debounce, timeout), Ok(None));
        drop(tx);
    }

    #[test]
    fn a_change_that_arrives_during_the_debounce_replaces_the_path() {
        let filter = ReloadFilter::new(vec![], vec![]);
        let (tx, rx) = mpsc::channel();
        tx.send(Ok(modify_event("/tmp/project/models.py"))).unwrap();
        let later = tx.clone();
        let sender = thread::spawn(move || {
            thread::sleep(Duration::from_millis(50));
            later
                .send(Ok(modify_event("/tmp/project/views.py")))
                .unwrap();
        });

        let changed = recv_change(
            &rx,
            &filter,
            Duration::from_millis(500),
            Duration::from_millis(10),
        );
        sender.join().unwrap();

        assert_eq!(changed, Ok(Some(PathBuf::from("/tmp/project/views.py"))));
        drop(tx);
    }

    /// The supervisor loop with a channel in place of the file watcher, and a
    /// `sleep` worker.
    #[cfg(unix)]
    #[test]
    fn a_watcher_error_ends_the_session_only_for_a_stopped_watcher_or_a_shutdown() {
        use super::supervise;
        use std::sync::atomic::{AtomicBool, Ordering};

        let command = ["sleep", "30"].map(String::from);
        let filter = ReloadFilter::new(vec![], vec![]);
        let paint = Paint { enabled: false };
        let run = |rx: &mpsc::Receiver<notify::Result<Event>>, shutdown: &AtomicBool| {
            supervise(
                &command,
                rx,
                &filter,
                Duration::from_millis(50),
                Duration::from_millis(200),
                shutdown,
                &paint,
            )
        };

        // No shutdown: a notify error does not end the session. Then the
        // watcher stops, and the session ends with the exit code 1.
        let (tx, rx) = mpsc::channel();
        tx.send(Err(notify::Error::generic("inotify watch limit")))
            .unwrap();
        drop(tx);
        let exit_code = run(&rx, &AtomicBool::new(false));
        assert!(matches!(exit_code, Ok(1)), "{exit_code:?}");

        // A shutdown arrives while the loop waits for the watcher, and the
        // watcher stops with it. This is a clean stop: the exit code is 0.
        let (tx, rx) = mpsc::channel::<notify::Result<Event>>();
        let shutdown = &AtomicBool::new(false);
        let exit_code = thread::scope(|scope| {
            scope.spawn(move || {
                thread::sleep(Duration::from_millis(100));
                shutdown.store(true, Ordering::SeqCst);
                drop(tx);
            });
            run(&rx, shutdown)
        });
        assert!(matches!(exit_code, Ok(0)), "{exit_code:?}");
    }

    /// The supervisor loop with a worker that fails at once, as for a port in use.
    #[cfg(unix)]
    #[test]
    fn a_failed_first_start_ends_the_session_with_the_exit_code_of_the_worker() {
        use super::supervise;
        use std::sync::atomic::AtomicBool;

        let command = ["sh", "-c", "exit 3"].map(String::from);
        let filter = ReloadFilter::new(vec![], vec![]);
        // The watcher stays alive while the loop polls the worker. If the loop
        // waits for changes, the watcher stops later and the exit code is 1.
        let (tx, rx) = mpsc::channel::<notify::Result<Event>>();
        thread::spawn(move || {
            thread::sleep(Duration::from_secs(5));
            drop(tx);
        });

        let exit_code = supervise(
            &command,
            &rx,
            &filter,
            Duration::from_millis(50),
            Duration::from_millis(20),
            &AtomicBool::new(false),
            &Paint { enabled: false },
        );

        assert!(matches!(exit_code, Ok(3)), "{exit_code:?}");
    }

    #[test]
    fn wait_for_child_exit_gives_the_status_of_a_child_that_exits_in_time() {
        let mut child = Command::new("sh")
            .arg("-c")
            .arg("sleep 0.1; exit 3")
            .spawn()
            .unwrap();

        let status = wait_for_child_exit(&mut child, Duration::from_secs(30)).unwrap();

        assert_eq!(status.and_then(|status| status.code()), Some(3));
    }

    #[test]
    fn wait_for_child_exit_gives_none_after_the_timeout() {
        let mut child = Command::new("sh")
            .arg("-c")
            .arg("sleep 30")
            .spawn()
            .unwrap();
        let started = Instant::now();

        let status = wait_for_child_exit(&mut child, Duration::from_millis(100));
        let waited = started.elapsed();
        child.kill().unwrap();
        child.wait().unwrap();

        assert!(matches!(status, Ok(None)), "{status:?}");
        assert!(waited >= Duration::from_millis(100), "{waited:?}");
    }

    /// The tests that change the action of SIGHUP run one at a time.
    #[cfg(unix)]
    static SIGHUP_ACTION: std::sync::Mutex<()> = std::sync::Mutex::new(());

    #[cfg(unix)]
    #[test]
    fn sighup_is_ignored_reads_the_current_action() {
        use super::sighup_is_ignored;

        let _action = SIGHUP_ACTION.lock().unwrap();
        // SAFETY: SIG_IGN and SIG_DFL install no Rust code. No test of this
        // binary sends SIGHUP.
        let previous = unsafe { libc::signal(libc::SIGHUP, libc::SIG_IGN) };
        let ignored = sighup_is_ignored();
        unsafe { libc::signal(libc::SIGHUP, libc::SIG_DFL) };
        let default = sighup_is_ignored();
        unsafe { libc::signal(libc::SIGHUP, previous) };

        assert!(ignored);
        assert!(!default);
    }

    /// Wait until the file has `expected` as its content. Stop when the
    /// supervisor ends first.
    #[cfg(unix)]
    fn wait_for_content<T>(
        path: &std::path::Path,
        expected: &str,
        supervisor: &thread::JoinHandle<T>,
    ) {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let content = std::fs::read_to_string(path).unwrap_or_default();
            if content == expected {
                return;
            }
            assert!(
                !supervisor.is_finished() && Instant::now() < deadline,
                "worker starts: {content:?}, expected {expected:?}"
            );
            thread::sleep(Duration::from_millis(10));
        }
    }

    /// The supervisor loop with a real watcher and a `sh` worker. `ctrlc`
    /// takes one handler for each process, so only this test starts the loop.
    #[cfg(unix)]
    #[test]
    fn supervisor_starts_a_new_worker_after_a_change_and_stops_on_sigterm() {
        use super::run_dev_reloader_inner;

        let root = TempDir::new("supervisor");
        let watched = root.0.join("project");
        std::fs::create_dir_all(&watched).unwrap();
        // Outside the watched directory: the worker writes its reload count here.
        let starts = root.0.join("starts");
        // The first worker runs until the reload stops it. The next one fails.
        let script = r#"echo "$DJANGO_BOLT_DEV_RELOAD_COUNT" >> "$0"
            [ "$DJANGO_BOLT_DEV_RELOAD_COUNT" = 0 ] && exec sleep 30
            exit 7"#;
        let command = ["sh", "-c", script, starts.to_str().unwrap()].map(String::from);
        let watch_paths = vec![
            // A path that does not exist is not watched, and is not an error.
            root.0.join("missing").to_string_lossy().into_owned(),
            watched.to_string_lossy().into_owned(),
        ];

        let action = SIGHUP_ACTION.lock().unwrap();
        // As under `nohup`. The supervisor must keep this action.
        // SAFETY: SIG_IGN installs no Rust code.
        unsafe { libc::signal(libc::SIGHUP, libc::SIG_IGN) };
        let supervisor = thread::spawn(move || {
            run_dev_reloader_inner(command.to_vec(), watch_paths, vec![], vec![], 50, false)
        });
        wait_for_content(&starts, "0\n", &supervisor);
        assert!(super::sighup_is_ignored());
        drop(action);

        std::fs::write(watched.join("views.py"), "VALUE = 1\n").unwrap();
        // The second worker gets the reload count 1. Its failure is not a
        // failed first start, so the supervisor continues.
        wait_for_content(&starts, "0\n1\n", &supervisor);
        thread::sleep(Duration::from_millis(300));
        assert!(!supervisor.is_finished());

        // The supervisor has its signal handler: a worker started.
        // SAFETY: the signal goes to this process, which handles it.
        unsafe { libc::kill(libc::getpid(), libc::SIGTERM) };
        let exit_code = supervisor.join().unwrap();
        assert!(
            matches!(exit_code, Ok(0)),
            "the supervisor did not stop cleanly"
        );
    }

    #[test]
    fn exit_status_names_the_exit_code() {
        assert_eq!(format_exit_status(exit_status(3)), "exit code 3");
    }

    #[cfg(unix)]
    #[test]
    fn exit_status_names_a_signal() {
        use std::os::unix::process::ExitStatusExt;

        assert_eq!(
            format_exit_status(ExitStatus::from_raw(libc::SIGKILL)),
            "terminated by signal"
        );
    }

    #[test]
    fn colors_need_a_terminal_without_no_color_or_a_dumb_term() {
        assert!(color_enabled(true, false, None));
        assert!(color_enabled(true, false, Some("xterm-256color")));
        assert!(!color_enabled(false, false, None));
        assert!(!color_enabled(true, true, None));
        assert!(!color_enabled(true, false, Some("dumb")));
    }

    #[test]
    fn paint_adds_the_color_code_only_when_enabled() {
        let paint = Paint { enabled: true };
        assert_eq!(paint.dim("t"), "\x1b[2mt\x1b[0m");
        assert_eq!(paint.cyan("t"), "\x1b[36mt\x1b[0m");
        assert_eq!(paint.green("t"), "\x1b[32mt\x1b[0m");
        assert_eq!(paint.yellow("t"), "\x1b[33mt\x1b[0m");
        assert_eq!(paint.red("t"), "\x1b[31mt\x1b[0m");
        assert_eq!(Paint { enabled: false }.red("t"), "t");
    }

    #[test]
    fn display_path_is_relative_to_the_current_directory() {
        let cwd = std::env::current_dir().unwrap();
        let inside = PathBuf::from("api").join("views.py");
        assert_eq!(
            display_path(&cwd.join(&inside)),
            inside.display().to_string()
        );

        // Each absolute path is inside the root directory, so a test that
        // runs there has no outside path.
        if let Some(parent) = cwd.parent() {
            let outside = parent.join("other").join("app.py");
            assert_eq!(display_path(&outside), outside.display().to_string());
        }
    }
}
