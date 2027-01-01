from __future__ import annotations

import base64
import collections
import contextlib
import hashlib
import itertools
import os
import platform
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2

from .apps import PACKAGE_ROOT

DEFAULT_HOST = "127.0.0.1"
DEFAULT_TIMEOUT = 20.0


def child_pids(parent_pid: int) -> set[int]:
    """Return the PIDs of a process's direct children (POSIX only).

    Used to observe worker recycling: the ``runbolt`` supervisor forks one
    worker per slot, so a changing child-PID set is proof of recycles.

    ``pgrep -P`` is in both procps (Linux) and the BSD tools (macOS). The GNU
    ``ps --ppid`` option is not: macOS ``ps`` rejects it, and the set came
    back empty. ``pgrep`` exits 1 when there is no child, with empty output.
    """
    result = subprocess.run(
        ["pgrep", "-P", str(parent_pid)],
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    return {int(token) for token in result.stdout.split()}


@dataclass
class LoadResult:
    """Aggregate outcome of a :func:`generate_load` run.

    ``ok``       requests that eventually got a <400 response.
    ``failed``   requests that stayed failed after exhausting retries — genuine
                 downtime (no worker could serve the request).
    ``retried``  requests that hit a transient transport error / 5xx but
                 succeeded on a retry — the expected, benign consequence of a
                 keep-alive connection being closed by a graceful drain. A real
                 client (browser, load balancer, bombardier) reconnects and
                 retries idempotent GETs transparently, so this is *not*
                 downtime; it is tracked separately for observability.
    """

    ok: int
    failed: int
    retried: int
    errors: dict[str, int]

    @property
    def total(self) -> int:
        return self.ok + self.failed

    @property
    def failure_rate(self) -> float:
        return self.failed / self.total if self.total else 1.0


def generate_load(
    url: str,
    *,
    duration_s: float,
    concurrency: int = 16,
    timeout_s: float = 3.0,
    max_attempts: int = 4,
    on_tick: Callable[[], None] | None = None,
    tick_interval: float = 0.25,
    expected_status: int | None = None,
) -> LoadResult:
    """Bombard *url* with concurrent keep-alive requests for *duration_s*.

    A dependency-free stand-in for an external load tool (bombardier/wrk): each
    worker thread drives its own connection-pooled ``httpx2.Client`` so requests
    reuse connections the way a real client does.

    Only idempotent GETs are issued, so — like any real HTTP client or load
    balancer — a transient transport error or 5xx is retried on a fresh
    connection up to ``max_attempts`` times. A request counts as ``failed`` only
    if every attempt fails, which is the true "server dropped the request /
    there was no accepting process" signal. Transient errors that a retry
    recovers from are counted in ``retried`` (see :class:`LoadResult`).

    With ``expected_status``, only a response with that status is a success.
    If not, each status below 500 is a success.

    ``on_tick`` is invoked from a side thread every ``tick_interval`` seconds
    (e.g. to sample worker PIDs) for the duration of the run.
    """
    deadline = time.monotonic() + duration_s
    stop = threading.Event()
    lock = threading.Lock()
    counters = {"ok": 0, "failed": 0, "retried": 0}
    errors: collections.Counter[str] = collections.Counter()

    def worker() -> None:
        ok = 0
        failed = 0
        retried = 0
        local_errors: collections.Counter[str] = collections.Counter()
        with httpx2.Client(timeout=timeout_s, trust_env=False) as client:
            while not stop.is_set() and time.monotonic() < deadline:
                succeeded = False
                had_retry = False
                for attempt in range(max_attempts):
                    try:
                        response = client.get(url)
                        if expected_status is None:
                            succeeded = response.status_code < 500
                        else:
                            succeeded = response.status_code == expected_status
                        if succeeded:
                            break
                        local_errors[f"status={response.status_code}"] += 1
                    except httpx2.HTTPError as exc:
                        local_errors[type(exc).__name__] += 1
                    had_retry = True
                    time.sleep(0.02 * (attempt + 1))
                if succeeded:
                    ok += 1
                    if had_retry:
                        retried += 1
                else:
                    failed += 1
        with lock:
            counters["ok"] += ok
            counters["failed"] += failed
            counters["retried"] += retried
            errors.update(local_errors)

    def ticker() -> None:
        while not stop.is_set() and time.monotonic() < deadline:
            if on_tick is not None:
                on_tick()
            time.sleep(tick_interval)

    threads = [threading.Thread(target=worker, name=f"load-{i}") for i in range(concurrency)]
    tick_thread = threading.Thread(target=ticker, name="load-ticker") if on_tick is not None else None
    for thread in threads:
        thread.start()
    if tick_thread is not None:
        tick_thread.start()
    try:
        for thread in threads:
            thread.join()
    finally:
        stop.set()
        if tick_thread is not None:
            tick_thread.join()

    return LoadResult(
        ok=counters["ok"],
        failed=counters["failed"],
        retried=counters["retried"],
        errors=dict(errors),
    )


# Under pytest-xdist, each worker takes server ports from its own block of this
# range. The range is below the ephemeral ports (32768 and up on Linux, 49152 and
# up on macOS and Windows), so no port from bind(0) falls into it.
_WORKER_PORTS = range(20000, 32768)
_port_offsets = itertools.count()


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
        return True


def get_free_port(host: str = DEFAULT_HOST) -> int:
    """Return a free port for a test server.

    A port from bind(0) is free only until its socket closes. A parallel
    pytest-xdist worker can get the same port before the server binds it, so
    each worker uses its own block of ``_WORKER_PORTS``. A serial run, or a run
    without the worker count, lets the OS pick the port.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    worker_count = os.environ.get("PYTEST_XDIST_WORKER_COUNT")
    if worker is None or worker_count is None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            return int(sock.getsockname()[1])

    # A worker that xdist starts again after a crash gets a new id, such as gw4
    # of 4. The modulo keeps its block in the range.
    block_size = len(_WORKER_PORTS) // int(worker_count)
    start = _WORKER_PORTS.start + (int(worker.removeprefix("gw")) % int(worker_count)) * block_size
    for _ in range(block_size):
        port = start + next(_port_offsets) % block_size
        if _port_is_free(host, port):
            return port
    raise RuntimeError(f"pytest-xdist worker {worker} has no free port in {start}-{start + block_size - 1}")


def _listening_inodes_for_port(port: int) -> set[str]:
    """Socket inodes in LISTEN state on *port*, from /proc/net/tcp{,6} (Linux)."""
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as handle:
                lines = handle.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":  # 0A == TCP_LISTEN
                continue
            if int(fields[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(fields[9])
    return inodes


def _descendant_pids(root_pid: int) -> set[int]:
    """*root_pid* plus all its descendants, walked from the /proc ppid graph."""
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        # The ppid is field 4, after the parenthesised comm — which may itself
        # contain spaces or parentheses, so split after the LAST ')'.
        ppid = int(stat.rpartition(")")[2].split()[1])
        children.setdefault(ppid, []).append(int(entry))
    pids = {root_pid}
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in pids:
                pids.add(child)
                stack.append(child)
    return pids


def _process_tree_owns_listener(root_pid: int, port: int) -> bool | None:
    """Whether *root_pid*'s process tree holds the LISTEN socket on *port*.

    Guards against the stale-server flake: a lingering server from a previous
    run answers the readiness probe while the freshly spawned runbolt dies on
    "address in use" — every request then silently hits the wrong server.
    Returns ``None`` where ownership can't be established (non-Linux); callers
    must treat that as "unknown", not as confirmation.
    """
    if not sys.platform.startswith("linux"):
        return None
    targets = {f"socket:[{inode}]" for inode in _listening_inodes_for_port(port)}
    if not targets:
        return False
    for pid in _descendant_pids(root_pid):
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") in targets:
                    return True
            except OSError:
                continue
    return False


def _normalize_python_source(content: str) -> str:
    return textwrap.dedent(content).lstrip()


def _python_list_literal(items: list[str]) -> str:
    if not items:
        return "[]"

    lines = ["["]
    lines.extend(f'    "{item}",' for item in items)
    lines.append("]")
    return "\n".join(lines)


def _terminate_process(process: subprocess.Popen[str], timeout: float = 5.0) -> tuple[str, str]:
    """Stop the process and its process group, and return their output.

    Let a live supervisor stop its children before signalling the group.
    A second SIGTERM can interrupt a child's coverage write during shutdown.
    Signal the group if its leader exited or graceful shutdown times out.
    All waits have a limit.
    """
    if platform.system() == "Windows":
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                process.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        with contextlib.suppress(ProcessLookupError):
            if process.poll() is None:
                process.terminate()
            else:
                os.killpg(process.pid, signal.SIGTERM)

    try:
        return process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if platform.system() == "Windows":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                process.kill()
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                return process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
    return process.communicate(timeout=timeout)


class _DrainedPopen(subprocess.Popen):
    """A ``Popen`` that reads its stdout and stderr pipes while the process runs.

    Without this, a server that writes more than the pipe buffer of the OS
    (about 64 KB) blocks in its next write, and stops answering requests.
    One daemon thread reads each pipe into a buffer. ``communicate()`` waits
    for the process and the readers, then returns all of the output, as for
    a plain ``Popen``.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._output: dict[str, list[str]] = {"stdout": [], "stderr": []}
        self._readers = [
            threading.Thread(target=self._drain, args=(pipe, self._output[name]), daemon=True)
            for name, pipe in (("stdout", self.stdout), ("stderr", self.stderr))
        ]
        for reader in self._readers:
            reader.start()

    @staticmethod
    def _drain(pipe: Any, chunks: list[str]) -> None:
        for chunk in iter(lambda: pipe.read(8192), ""):
            chunks.append(chunk)
        pipe.close()

    def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[str, str]:
        if input is not None:
            raise ValueError("_DrainedPopen has no stdin")
        deadline = None if timeout is None else time.monotonic() + timeout
        self.wait(timeout=timeout)
        for reader in self._readers:
            reader.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
            if reader.is_alive():
                # A child process still holds the pipe open, as for a plain Popen.
                raise subprocess.TimeoutExpired(self.args, timeout)
        return "".join(self._output["stdout"]), "".join(self._output["stderr"])


def _spawn_process(command: list[str], cwd: Path, env: dict[str, str]) -> subprocess.Popen[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["preexec_fn"] = os.setsid
    return _DrainedPopen(command, **kwargs)


def _raise_process_failure(process: subprocess.Popen[str], message: str) -> None:
    stdout, stderr = _terminate_process(process)
    raise AssertionError(f"{message}\nexit_code={process.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}")


@dataclass
class RunningServer:
    # ``project`` is optional so callers that spawn the server outside
    # ``create_server_project``/``ServerProject.start`` (e.g. single-file
    # nanodjango apps spawned via ``python myapp.py runbolt``) can still
    # reuse the wait-and-poll machinery. ``RunningServer`` itself never
    # accesses ``project``.
    project: ServerProject | None
    process: subprocess.Popen[str]
    host: str
    port: int
    startup_path: str
    timeout: float = DEFAULT_TIMEOUT
    client: httpx2.Client = field(init=False)
    _stdout: str | None = field(default=None, init=False)
    _stderr: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.client = httpx2.Client(timeout=self.timeout, follow_redirects=True, trust_env=False)
        self.wait_until_ready()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, path: str) -> str:
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    def wait_until_ready(self) -> None:
        deadline = time.time() + self.timeout
        foreign_listener = False
        while time.time() < deadline:
            if self.process.poll() is not None:
                _raise_process_failure(
                    self.process,
                    "runbolt exited before the server became ready"
                    " (a stale server holding the port causes 'address in use' here)",
                )
            try:
                response = self.client.get(self.url(self.startup_path))
                probe_ok = response.status_code < 500
            except httpx2.HTTPError:
                probe_ok = False
            if probe_ok:
                # A 200 alone is not proof of readiness: a stale server from a
                # previous run answers the probe just as happily while our
                # process is still starting (or dying on "address in use").
                # Only trust the probe once the LISTEN socket is provably held
                # by the process tree we spawned.
                if _process_tree_owns_listener(self.process.pid, self.port) is not False:
                    return
                foreign_listener = True
            time.sleep(0.05)
        message = f"Server did not become ready on {self.base_url}{self.startup_path}"
        if foreign_listener:
            message += (
                f" — a server IS answering on port {self.port}, but its listening socket is"
                " not owned by the spawned runbolt process tree (stale server from a previous run?)"
            )
        _raise_process_failure(self.process, message)

    def wait_for_workers(self, count: int, path: str = "/pid") -> set[int]:
        """Wait until ``count`` workers answer ``path``, and return their PIDs.

        The server is ready when one worker answers. Each worker binds its own
        ``SO_REUSEPORT`` socket after its own startup. The kernel gives a new
        connection only to a socket that listens. Thus a test that starts
        before the last bind sends no request to the late workers.

        Each probe sends ``Connection: close``, so each probe opens a new
        connection, and the kernel selects a socket again. ``path`` must
        answer JSON with a ``pid`` key.
        """
        pids: set[int] = set()
        deadline = time.monotonic() + self.timeout
        while len(pids) < count:
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"only {len(pids)} of {count} workers answered {path} in {self.timeout} s: {sorted(pids)}"
                )
            response = self.get(path, headers={"Connection": "close"})
            assert response.status_code == 200, f"{path} answered {response.status_code}: {response.text}"
            pid = response.json()["pid"]
            if pid in pids:
                time.sleep(0.05)
            pids.add(pid)
        return pids

    def request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        if self.process.poll() is not None:
            # Refuse to send the request: with our process dead, whatever
            # answers on this port is a different server, and asserting against
            # its responses is the silent-flake mode this guard exists to kill.
            self._stdout, self._stderr = _terminate_process(self.process)
            self.client.close()
            raise AssertionError(
                f"runbolt exited (code {self.process.returncode}) before {method} {path};"
                f" refusing to talk to whatever now owns port {self.port}"
                f"\nstdout:\n{self._stdout}\nstderr:\n{self._stderr}"
            )
        return self.client.request(method, self.url(path), **kwargs)

    def get(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("GET", path, **kwargs)

    def wait_for_response(
        self,
        path: str,
        predicate: Callable[[httpx2.Response], bool],
        *,
        timeout: float = DEFAULT_TIMEOUT,
        interval: float = 0.2,
        **kwargs: Any,
    ) -> httpx2.Response:
        deadline = time.time() + timeout
        last_error: Exception | None = None
        while time.time() < deadline:
            if self.process.poll() is not None:
                _raise_process_failure(self.process, f"runbolt exited while waiting for {path}")
            try:
                response = self.get(path, **kwargs)
                if predicate(response):
                    return response
            except httpx2.HTTPError as exc:
                last_error = exc
            time.sleep(interval)
        if last_error is not None:
            raise AssertionError(f"Timed out waiting for {path}: {last_error}") from last_error
        raise AssertionError(f"Timed out waiting for {path}")

    def wait_for_json(
        self,
        path: str,
        predicate: Callable[[Any], bool],
        *,
        timeout: float = DEFAULT_TIMEOUT,
        interval: float = 0.2,
        **kwargs: Any,
    ) -> Any:
        response = self.wait_for_response(
            path,
            lambda current: current.status_code == 200 and predicate(current.json()),
            timeout=timeout,
            interval=interval,
            **kwargs,
        )
        return response.json()

    def wait_for_text(
        self,
        path: str,
        expected_substring: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        interval: float = 0.2,
        **kwargs: Any,
    ) -> str:
        response = self.wait_for_response(
            path,
            lambda current: current.status_code == 200 and expected_substring in current.text,
            timeout=timeout,
            interval=interval,
            **kwargs,
        )
        return response.text

    def stop(self) -> tuple[str, str]:
        if self._stdout is None or self._stderr is None:
            self.client.close()
            self._stdout, self._stderr = _terminate_process(self.process)
        return self._stdout, self._stderr

    def __enter__(self) -> RunningServer:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


@dataclass
class ServerProject:
    root: Path
    package_name: str
    python_executable: str
    preserve_pythonpath: bool = True
    extra_pythonpath: list[str] = field(default_factory=list)

    def path(self, relative_path: str) -> Path:
        return self.root / relative_path

    def write_file(self, relative_path: str, content: str | bytes) -> Path:
        path = self.path(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        os.close(fd)
        temporary_path = Path(temporary_name)
        try:
            if isinstance(content, bytes):
                temporary_path.write_bytes(content)
            else:
                temporary_path.write_text(_normalize_python_source(content))
            temporary_path.replace(path)
            current_time = time.time()
            os.utime(path, (current_time, current_time))
        finally:
            temporary_path.unlink(missing_ok=True)
        return path

    def write_project_api(self) -> Path:
        source = "\n".join(
            [
                "from __future__ import annotations",
                "",
                "from django_bolt import BoltAPI",
                "",
                "api = BoltAPI()",
                "",
                "",
                '@api.get("/health")',
                "async def health():",
                '    return {"status": "ok"}',
            ]
        )
        source = f"{source}\n"
        return self.write_file(
            f"{self.package_name}/api.py",
            source,
        )

    def install_api(self, source: Path | str) -> Path:
        """Install a real, self-contained module as the project's ``api.py``.

        Unlike :meth:`write_project_api` (which writes the fixed default
        readiness app), this copies a vetted ``.py`` file verbatim. The module
        under test is real Python in the repo, so it gets full linting,
        type-checking and IDE support, and the same file can be imported by
        ``TestClient`` for fast in-process coverage. The module must be
        self-contained (define its own ``api = BoltAPI()`` and a ``/health``
        route, no relative imports) so it copies cleanly into the subprocess.
        """
        # Read as bytes so write_file copies the file byte-for-byte. The str path
        # runs _normalize_python_source (dedent + lstrip), which would not be verbatim.
        content = Path(source).read_bytes()
        return self.write_file(f"{self.package_name}/api.py", content)

    def read_file(self, relative_path: str) -> str:
        return self.path(relative_path).read_text()

    def spawn(
        self,
        *,
        dev: bool = False,
        processes: int = 1,
        extra_args: list[str] | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[str], int]:
        """Spawn ``runbolt`` and return the process plus the port it was given.

        Unlike :meth:`start`, this does not wait for readiness — so tests can
        assert on startup *failures* (the process must exit, with which code,
        saying what) instead of having the readiness probe turn them into an
        AssertionError first.
        """
        if dev and not (self.root / self.package_name / "api.py").exists():
            raise ValueError(
                "runbolt --dev watches files in the temp project, but this project has no "
                "<package>/api.py on disk (api_module loads by import path) — the reload "
                "watcher would never see changes. Use api_source= for --dev/reload tests."
            )

        port = get_free_port(host) if port is None else port
        command = [
            self.python_executable,
            str(self.path("manage.py")),
            "runbolt",
            "--host",
            host,
            "--port",
            str(port),
        ]
        if dev:
            command.append("--dev")
        if processes != 1:
            command.extend(["--processes", str(processes)])
        if extra_args:
            command.extend(extra_args)

        return _spawn_process(command, cwd=self.root, env=self._process_env(env)), port

    def _process_env(self, env: dict[str, str] | None = None) -> dict[str, str]:
        """The environment of a subprocess of this project, with its PYTHONPATH."""
        process_env = os.environ.copy()
        process_env.update(env or {})
        existing_pythonpath = process_env.get("PYTHONPATH", "")
        pythonpath_parts = [str(self.root), *self.extra_pythonpath]
        if self.preserve_pythonpath and existing_pythonpath:
            pythonpath_parts.append(existing_pythonpath)
        process_env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
        return process_env

    def manage(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """Run ``manage.py <args>`` for this project, for example ``migrate``, before the server starts.

        Raises ``subprocess.CalledProcessError`` with the output when the command fails.
        """
        return subprocess.run(
            [self.python_executable, str(self.path("manage.py")), *args],
            cwd=self.root,
            env=self._process_env(env),
            check=True,
            capture_output=True,
            text=True,
        )

    def start(
        self,
        *,
        dev: bool = False,
        processes: int = 1,
        extra_args: list[str] | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        startup_path: str = "/health",
        timeout: float = DEFAULT_TIMEOUT,
        env: dict[str, str] | None = None,
    ) -> RunningServer:
        process, port = self.spawn(
            dev=dev,
            processes=processes,
            extra_args=extra_args,
            host=host,
            port=port,
            env=env,
        )
        return RunningServer(
            project=self,
            process=process,
            host=host,
            port=port,
            startup_path=startup_path,
            timeout=timeout,
        )


def postgres_settings(params: dict[str, Any], *, engine: str = "django.db.backends.postgresql", **options: Any) -> str:
    """Django ``DATABASES["default"]`` for the settings of a server project.

    ``params`` comes from the ``postgres_database`` fixture.
    """
    database = {
        "ENGINE": engine,
        "NAME": params["dbname"],
        "USER": params.get("user", ""),
        "PASSWORD": params.get("password", ""),
        "HOST": params.get("host", ""),
        "PORT": params.get("port", ""),
        **options,
    }
    return f'DATABASES["default"] = {database!r}'


def access_log_settings(level: str = "INFO") -> str:
    """Django ``LOGGING`` that writes the ``django.server`` logger at ``level`` to ``access.log``.

    The file is in the project directory. Each line is the level and the message.
    """
    return f"""
LOGGING = {{
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {{"plain": {{"format": "%(levelname)s %(message)s"}}}},
    "handlers": {{
        "file": {{
            "class": "logging.FileHandler",
            "filename": str(BASE_DIR / "access.log"),
            "formatter": "plain",
        }}
    }},
    "loggers": {{
        "django.server": {{"handlers": ["file"], "level": "{level}", "propagate": False}}
    }},
}}
"""


def create_server_project(
    root: Path,
    *,
    package_name: str = "testproj",
    api_source: Path | str | None = None,
    api_module: str | None = None,
    urls_content: str = "urlpatterns = []\n",
    settings_extra: str = "",
    extra_files: dict[str, str | bytes] | None = None,
    installed_apps: list[str] | None = None,
    middleware: list[str] | None = None,
    templates: list[dict[str, Any]] | None = None,
    python_executable: str | None = None,
    preserve_pythonpath: bool = True,
) -> ServerProject:
    if api_module is not None and api_source is not None:
        raise ValueError("pass at most one of api_module= or api_source=")

    if api_module is not None and not preserve_pythonpath:
        raise ValueError(
            "api_module requires the repo source tree on the subprocess PYTHONPATH; "
            "isolated projects (preserve_pythonpath=False, e.g. artifact tests) must use api_source"
        )

    project = ServerProject(
        root=root,
        package_name=package_name,
        python_executable=python_executable or sys.executable,
        preserve_pythonpath=preserve_pythonpath,
    )
    root.mkdir(parents=True, exist_ok=True)
    package_dir = root / package_name
    package_dir.mkdir(parents=True, exist_ok=True)

    installed_apps = installed_apps or []
    middleware = middleware or []
    templates = templates or []
    all_installed_apps = [
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "django_bolt",
        *installed_apps,
    ]

    project.write_file(f"{package_name}/__init__.py", "")
    settings_lines = [
        "from pathlib import Path",
        "",
        "BASE_DIR = Path(__file__).resolve().parent.parent",
        'SECRET_KEY = "django-bolt-server-integration"',
        "DEBUG = True",
        'ALLOWED_HOSTS = ["*"]',
        f"INSTALLED_APPS = {_python_list_literal(all_installed_apps)}",
        "DATABASES = {",
        '    "default": {',
        '        "ENGINE": "django.db.backends.sqlite3",',
        '        "NAME": str(BASE_DIR / "db.sqlite3"),',
        "    }",
        "}",
        "USE_TZ = True",
        'TIME_ZONE = "UTC"',
        f'ROOT_URLCONF = "{package_name}.urls"',
        'DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"',
        f"MIDDLEWARE = {middleware!r}",
        f"TEMPLATES = {templates!r}",
    ]
    if api_module is not None:
        settings_lines.append(f"BOLT_API = [{api_module!r}]")
    settings_source = "\n".join(settings_lines)
    normalized_settings_extra = _normalize_python_source(settings_extra).rstrip()
    if normalized_settings_extra:
        settings_source = f"{settings_source}\n\n{normalized_settings_extra}"
    settings_source = f"{settings_source}\n"
    project.write_file(
        f"{package_name}/settings.py",
        settings_source,
    )
    project.write_file(f"{package_name}/urls.py", urls_content)
    if api_module is not None:
        # Load the app by import path via ``BOLT_API`` — no file copy. Put the
        # package root on the subprocess path so ``tests.integration.apps.*``
        # resolves to the same module the in-process client imports.
        project.extra_pythonpath = [str(PACKAGE_ROOT)]
    elif api_source is not None:
        project.install_api(api_source)
    else:
        project.write_project_api()
    project.write_file(
        "manage.py",
        f"""
        import os
        import sys

        if __name__ == "__main__":
            os.environ.setdefault("DJANGO_SETTINGS_MODULE", "{package_name}.settings")
            from django.core.management import execute_from_command_line

            execute_from_command_line(sys.argv)
        """,
    )

    for relative_path, content in (extra_files or {}).items():
        project.write_file(relative_path, content)

    return project


def attempt_ws_upgrade(
    host: str, port: int, path: str, *, headers: dict[str, str] | None = None, timeout: float = 5.0
) -> tuple[str, str]:
    """Send a raw WebSocket upgrade request and return (status_line, body_text).

    Unlike `SimpleWebSocketClient`, this captures the full response (including
    the error body) so a *rejected* upgrade can be inspected rather than
    asserting a 101 handshake. A `Host` in *headers* takes the place of the
    address of the server.
    """
    key = base64.b64encode(secrets.token_bytes(16)).decode()
    has_host = any(name.lower() == "host" for name in headers or {})
    request = "\r\n".join(
        [
            f"GET {path} HTTP/1.1",
            *([] if has_host else [f"Host: {host}:{port}"]),
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            *(f"{name}: {value}" for name, value in (headers or {}).items()),
            "",
            "",
        ]
    )

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(request.encode("utf-8"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)

        header_part, _, body_part = bytes(buf).partition(b"\r\n\r\n")
        header_text = header_part.decode("utf-8", errors="replace")

        content_length = 0
        for line in header_text.splitlines()[1:]:
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
                break

        body = bytearray(body_part)
        while len(body) < content_length:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body.extend(chunk)

    status_line = header_text.splitlines()[0] if header_text else ""
    return status_line, body.decode("utf-8", errors="replace")


class SimpleWebSocketClient:
    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.host = host
        self.port = port
        self.path = path if path.startswith("/") else f"/{path}"
        self.headers = headers or {}
        self.timeout = timeout
        self.socket: socket.socket | None = None
        # Headers of the 101 response, lowercase names.
        self.response_headers: dict[str, str] = {}
        self._pending = b""

    def connect(self) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        request_lines = [
            f"GET {self.path} HTTP/1.1",
            f"Host: {self.host}:{self.port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for header, value in self.headers.items():
            request_lines.append(f"{header}: {value}")
        request_lines.append("")
        request_lines.append("")

        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        sock.sendall("\r\n".join(request_lines).encode("utf-8"))

        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                raise AssertionError("WebSocket handshake failed before headers completed")
            response += chunk

        # Keep frame bytes that arrive with the headers, such as an early close.
        header_bytes, self._pending = response.split(b"\r\n\r\n", 1)
        header_text = header_bytes.decode("utf-8", errors="replace")
        status_line = header_text.splitlines()[0]
        assert "101" in status_line, f"Unexpected WebSocket handshake response: {header_text}"

        headers: dict[str, str] = {}
        for line in header_text.splitlines()[1:]:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()

        accept = headers.get("sec-websocket-accept")
        expected_accept = base64.b64encode(
            hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest()
        ).decode()
        assert accept == expected_accept, f"Unexpected Sec-WebSocket-Accept: {accept}"
        self.response_headers = headers
        self.socket = sock

    def _require_socket(self) -> socket.socket:
        if self.socket is None:
            raise AssertionError("WebSocket client is not connected")
        return self.socket

    def _recv_exact(self, length: int) -> bytes:
        sock = self._require_socket()
        chunks = bytearray(self._pending[:length])
        self._pending = self._pending[length:]
        while len(chunks) < length:
            chunk = sock.recv(length - len(chunks))
            if not chunk:
                raise AssertionError("WebSocket connection closed while reading a frame")
            chunks.extend(chunk)
        return bytes(chunks)

    @staticmethod
    def encode_frame(opcode: int, payload: bytes, *, fin: bool = True, rsv: int = 0) -> bytes:
        """One masked frame. ``fin=False`` makes a fragment, ``rsv`` sets the reserved bits."""
        frame = bytearray()
        frame.append((0x80 if fin else 0) | (rsv << 4) | opcode)

        payload_length = len(payload)
        mask = secrets.token_bytes(4)
        if payload_length < 126:
            frame.append(0x80 | payload_length)
        elif payload_length < 65536:
            frame.append(0x80 | 126)
            frame.extend(payload_length.to_bytes(2, "big"))
        else:
            frame.append(0x80 | 127)
            frame.extend(payload_length.to_bytes(8, "big"))

        frame.extend(mask)
        frame.extend(payload[index] ^ mask[index % 4] for index in range(payload_length))
        return bytes(frame)

    def _send_frame(self, opcode: int, payload: bytes, *, fin: bool = True, rsv: int = 0) -> None:
        """Send one masked frame. ``fin=False`` sends a fragment, ``rsv`` sets the reserved bits."""
        self._require_socket().sendall(self.encode_frame(opcode, payload, fin=fin, rsv=rsv))

    def _receive_frame(self) -> tuple[int, bytes]:
        header = self._recv_exact(2)
        opcode = header[0] & 0x0F
        masked = bool(header[1] & 0x80)
        payload_length = header[1] & 0x7F

        if payload_length == 126:
            payload_length = int.from_bytes(self._recv_exact(2), "big")
        elif payload_length == 127:
            payload_length = int.from_bytes(self._recv_exact(8), "big")

        mask = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(payload_length)
        if masked:
            payload = bytes(payload[index] ^ mask[index % 4] for index in range(payload_length))
        return opcode, payload

    def send_text(self, message: str) -> None:
        self._send_frame(0x1, message.encode("utf-8"))

    def send_bytes(self, message: bytes) -> None:
        self._send_frame(0x2, message)

    def receive_text(self) -> str:
        opcode, payload = self._receive_frame()
        assert opcode == 0x1, f"Expected text frame, got opcode {opcode}"
        return payload.decode("utf-8")

    def receive_close(self) -> tuple[int, str]:
        opcode, payload = self._receive_frame()
        assert opcode == 0x8, f"Expected close frame, got opcode {opcode}"
        if len(payload) >= 2:
            code = int.from_bytes(payload[:2], "big")
            reason = payload[2:].decode("utf-8")
            return code, reason
        return 1005, ""

    def close(self, code: int = 1000) -> None:
        if self.socket is None:
            return
        with contextlib.suppress(OSError):
            self._send_frame(0x8, code.to_bytes(2, "big"))
        with contextlib.suppress(OSError):
            self.socket.close()
        self.socket = None

    def __enter__(self) -> SimpleWebSocketClient:
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
