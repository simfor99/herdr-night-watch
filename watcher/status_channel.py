"""Bounded, versioned status-only pipe server; never starts a night run."""
from __future__ import annotations

from collections.abc import Callable
import concurrent.futures
import contextlib
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from functools import partial

VERSION = 1
MAX_FRAME = 256 * 1024
REQUEST_SECONDS = 25.0  # Leaves five seconds for client I/O and cleanup.
QUOTA_REFRESH_INTERVAL_SECONDS = 45.0
QUOTA_IDLE_PAUSE_SECONDS = 120.0
QUOTA_MAX_STDOUT_BYTES = 64 * 1024
QUOTA_FETCHER_TIMEOUTS = {
    "agy": 30.0,
    "glm": 12.0,
    "codex": 18.0,
    "claude": 15.0,
    "qwen": 20.0,
}
_children_lock = threading.Lock()
_children: set[subprocess.Popen] = set()


class CleanupFailed(BaseException):
    pass


class ChannelClosed(BaseException):
    pass


def remaining(deadline: float, cap: float) -> float:
    seconds = min(cap, deadline - time.monotonic())
    if seconds <= 0:
        raise TimeoutError("Status deadline exceeded")
    return seconds


def reap(child: subprocess.Popen) -> None:
    """Clean the dedicated command group, including descendants after parent exit."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.communicate(timeout=0.3)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        child.communicate(timeout=2)
    except subprocess.TimeoutExpired as error:
        raise CleanupFailed("Status child cleanup not confirmed") from error
    with _children_lock:
        _children.discard(child)


def run_bounded(arguments: list[str], deadline: float) -> subprocess.CompletedProcess:
    # Block termination during registration; otherwise EOF could orphan a child
    # in the gap between Popen returning and adding it to our cleanup set.
    blocked = {signal.SIGTERM, signal.SIGALRM}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        # Reset the inherited mask in a single-threaded exec wrapper. Never use
        # preexec_fn in this multi-threaded transport process.
        wrapper = "import os,signal,sys;signal.pthread_sigmask(signal.SIG_SETMASK,[]);os.execvp(sys.argv[1],sys.argv[1:])"
        child = subprocess.Popen([sys.executable, "-c", wrapper, *arguments], text=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
        with _children_lock:
            _children.add(child)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    try:
        stdout, stderr = child.communicate(timeout=remaining(deadline, 5))
        return subprocess.CompletedProcess(arguments, child.returncode, stdout, stderr)
    finally:
        reap(child)


def _quota_tools_dir() -> Path:
    override = os.environ.get("HERDR_NIGHT_WATCH_TOOLS")
    if override:
        return Path(override)
    checkout_tools = Path(__file__).resolve().parent.parent / "tools"
    if checkout_tools.is_dir():
        return checkout_tools
    return Path.home() / "projects" / "herdr-night-watch" / "tools"


def _resolve_fetcher_script(tools_dir: Path, filename: str) -> Path:
    candidate = tools_dir / filename
    if candidate.is_file():
        return candidate
    sibling = Path(__file__).resolve().parent / filename
    if sibling.is_file():
        return sibling
    return candidate


def _quota_fetcher_specs(tools_dir: Path, show_qwen: bool) -> list[tuple[str, list[str], float]]:
    specs: list[tuple[str, list[str], float]] = [
        ("agy", [sys.executable, str(_resolve_fetcher_script(tools_dir, "fetch_agy_quota.py"))], QUOTA_FETCHER_TIMEOUTS["agy"]),
        ("glm", [str(_resolve_fetcher_script(tools_dir, "fetch_glm.sh"))], QUOTA_FETCHER_TIMEOUTS["glm"]),
        ("codex", [sys.executable, str(_resolve_fetcher_script(tools_dir, "fetch_codex_quota.py"))], QUOTA_FETCHER_TIMEOUTS["codex"]),
        ("claude", [sys.executable, str(_resolve_fetcher_script(tools_dir, "fetch_claude_quota.py")), "--read"], QUOTA_FETCHER_TIMEOUTS["claude"]),
    ]
    if show_qwen:
        specs.append(
            ("qwen", [sys.executable, str(_resolve_fetcher_script(tools_dir, "fetch_qwen_quota.py"))], QUOTA_FETCHER_TIMEOUTS["qwen"])
        )
    return specs


def _quota_fetcher_path(arguments: list[str]) -> Path:
    return Path(arguments[1] if arguments[0] == sys.executable and len(arguments) > 1 else arguments[0])


def _missing_quota_fetchers(specs: list[tuple[str, list[str], float]]) -> list[str]:
    """Providers whose fetcher script file is absent, in fetcher order.

    Only a missing file counts. A failing fetcher, oversized output and a hidden
    Qwen are absent from this list; the caller requests only a shown Qwen.
    """
    return [name for name, argv, _ in specs if not _quota_fetcher_path(argv).is_file()]


def _group_has_live_members(group_id: int) -> bool:
    for entry in os.listdir("/proc"):
        if not entry.isdecimal():
            continue
        pid = int(entry)
        try:
            if os.getpgid(pid) != group_id:
                continue
        except ProcessLookupError:
            continue
        try:
            # The command name can contain spaces and closing parentheses.
            state, _, group, *_ = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            # A vanished PID is normal. An unreadable member is uncertain.
            try:
                current_group = os.getpgid(pid)
            except ProcessLookupError:
                continue
            if current_group == group_id:
                raise
            continue
        # The PID may have been reused between getpgid and the stat read.
        if int(group) == group_id and state not in {b"Z", b"X"}:
            return True
    return False


def _reap_quota_group(child: subprocess.Popen) -> None:
    # Keep the leader unreaped until after the last group signal. Its reserved
    # PID prevents another process group from acquiring this numeric ID.
    scan_error = None
    try:
        for sig, grace in ((signal.SIGTERM, 0.3), (signal.SIGKILL, 1.0)):
            deadline = time.monotonic() + grace
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, sig)
            while time.monotonic() < deadline:
                # A child created during the first scan may only appear in the
                # second. A dead member cannot fork after it has been observed.
                try:
                    empty = (not _group_has_live_members(child.pid)
                             and not _group_has_live_members(child.pid))
                except (OSError, ValueError, IndexError) as error:
                    # Keep signaling the reserved group even if a scan fails.
                    scan_error = error
                    empty = False
                if empty:
                    child.wait(timeout=remaining(deadline, grace))
                    return
                if sig == signal.SIGKILL:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, sig)
                time.sleep(0.02)
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
        raise CleanupFailed("Quota process group cleanup not confirmed") from error
    raise CleanupFailed("Quota process group cleanup not confirmed") from scan_error


def _run_quota_fetcher(
    arguments: list[str],
    timeout_s: float,
    stop_event: threading.Event,
    start: Callable[..., subprocess.Popen | None] | None = None,
) -> str | None:
    if stop_event.is_set():
        return None
    if not _quota_fetcher_path(arguments).is_file():
        return None
    wrapper = "import os,signal,sys;signal.pthread_sigmask(signal.SIG_SETMASK,[]);os.execvp(sys.argv[1],sys.argv[1:])"
    try:
        child = (start or subprocess.Popen)(
            [sys.executable, "-c", wrapper, *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    if child is None:
        return None

    try:
        with child.stdout as pipe:
            os.set_blocking(pipe.fileno(), False)
            deadline = time.monotonic() + timeout_s
            output = bytearray()
            while not stop_event.is_set() and time.monotonic() < deadline:
                # waitid observes the exit without releasing the group's ID.
                exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                chunk = pipe.read(QUOTA_MAX_STDOUT_BYTES + 1 - len(output))
                if chunk:
                    output.extend(chunk)
                    if len(output) > QUOTA_MAX_STDOUT_BYTES:
                        return None
                    continue
                if exited is not None:
                    if exited.si_code != os.CLD_EXITED or exited.si_status != 0:
                        return None
                    result = output.decode("utf-8", errors="replace")
                    return result if len(result.encode("utf-8")) <= QUOTA_MAX_STDOUT_BYTES else None
                stop_event.wait(0.02)
            return None
    except OSError:
        return None
    finally:
        _reap_quota_group(child)


class QuotaRefresher:
    """Non-blocking background quota sampler inside the persistent status channel.

    Runs the Linux-side quota fetchers in parallel without spawning new wsl.exe
    processes from Windows and never blocks `op: "status"` requests.
    """

    def __init__(
        self,
        *,
        tools_dir: Path | None = None,
        refresh_interval: float = QUOTA_REFRESH_INTERVAL_SECONDS,
        idle_pause: float = QUOTA_IDLE_PAUSE_SECONDS,
    ) -> None:
        self._tools_dir = tools_dir
        self._refresh_interval = refresh_interval
        self._idle_pause = idle_pause
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._show_qwen = False
        # A request authorizes one run for the current visibility activation.
        # Keep it reserved until publication so polling cannot queue duplicates.
        self._qwen_activation = 0
        self._qwen_requested = False
        self._last_request_monotonic = 0.0
        self._generation = 0
        self._fetched_unix_ms: int | None = None
        self._providers: dict[str, str | None] | None = None
        self._missing_fetchers: list[str] = []
        self._in_flight = False
        self._cleanup_error: CleanupFailed | None = None

    def snapshot(self, *, show_qwen: bool) -> dict:
        now = time.monotonic()
        with self._lock:
            if self._cleanup_error is not None:
                raise self._cleanup_error
            self._last_request_monotonic = now
            if show_qwen != self._show_qwen:
                self._show_qwen = show_qwen
                self._qwen_activation += 1
                self._qwen_requested = False
                if self._providers is not None:
                    self._providers.pop("qwen", None)
                if "qwen" in self._missing_fetchers:
                    self._missing_fetchers.remove("qwen")
            stale = (
                self._fetched_unix_ms is not None
                and time.time() * 1000.0 - self._fetched_unix_ms
                >= self._refresh_interval * 1000.0
            )
            if show_qwen and not self._qwen_requested and (
                self._providers is None or "qwen" not in self._providers or stale
            ):
                self._qwen_requested = True
                self._wake.set()
            if self._thread is None and not self._stop.is_set():
                self._in_flight = True
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()
            elif not self._in_flight and stale:
                self._wake.set()
            measured: dict = {
                "pending": self._providers is None,
                "in_flight": self._in_flight,
                "quota_generation": self._generation,
                "fetched_unix_ms": self._fetched_unix_ms,
                "providers": dict(self._providers) if self._providers is not None else {},
            }
            if self._providers is not None and self._missing_fetchers:
                # Optional field of a measured generation only.
                measured["missing_fetchers"] = list(self._missing_fetchers)
            return measured

    def raise_if_failed(self) -> None:
        with self._lock:
            if self._cleanup_error is not None:
                raise self._cleanup_error

    def _start_qwen(
        self, activation: int, arguments: list[str], **options
    ) -> subprocess.Popen | None:
        # Serialize the actual spawn with changes acknowledged by snapshot().
        with self._lock:
            if activation != self._qwen_activation or self._stop.is_set():
                return None
            return subprocess.Popen(arguments, **options)

    def _fetch(
        self, argv: list[str], timeout_s: float,
        start: Callable[..., subprocess.Popen | None] | None,
    ) -> str | None:
        try:
            return _run_quota_fetcher(argv, timeout_s, self._stop, start)
        except CleanupFailed as error:
            # Publish from the failing worker even if another fetcher is still running.
            with self._lock:
                if self._cleanup_error is None:
                    self._cleanup_error = error
                self._stop.set()
                self._in_flight = False
                self._providers = None
                self._missing_fetchers = []
                self._fetched_unix_ms = None
            return None

    def _run_once(
        self, qwen_activation: int | None
    ) -> tuple[dict[str, str | None], list[str]]:
        tools_dir = self._tools_dir if self._tools_dir is not None else _quota_tools_dir()
        specs = _quota_fetcher_specs(tools_dir, show_qwen=qwen_activation is not None)
        start_qwen = partial(self._start_qwen, qwen_activation)
        results: dict[str, str | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(specs)) as pool:
            futures = {
                pool.submit(self._fetch, argv, timeout_s, start_qwen if name == "qwen" else None): name
                for name, argv, timeout_s in specs
            }
            for future, name in futures.items():
                try:
                    results[name] = future.result()
                except Exception:  # noqa: BLE001
                    results[name] = None
        return results, _missing_quota_fetchers(specs)

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                # Consume the wake alongside its request. A request arriving
                # during a run must still wake the next cycle.
                self._wake.clear()
                qwen_activation = self._qwen_activation if self._qwen_requested else None
                idle_for = time.monotonic() - self._last_request_monotonic
                if qwen_activation is None and self._providers is not None and idle_for > self._idle_pause:
                    self._in_flight = False
                    should_pause = True
                else:
                    self._in_flight = True
                    should_pause = False
            if should_pause:
                self._wake.wait(timeout=1.0)
                continue
            results, missing = self._run_once(qwen_activation)
            with self._lock:
                if self._stop.is_set():
                    break
                if qwen_activation == self._qwen_activation:
                    self._qwen_requested = False
                elif qwen_activation is not None:
                    results.pop("qwen", None)
                    if "qwen" in missing:
                        missing.remove("qwen")
                self._providers = results
                self._missing_fetchers = missing
                self._generation += 1
                self._fetched_unix_ms = int(time.time() * 1000)
                self._in_flight = False
            self._wake.wait(timeout=self._refresh_interval)

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
            if thread.is_alive():
                raise CleanupFailed("Quota worker shutdown not confirmed")
        self.raise_if_failed()


def _alarm(_signum, _frame):
    raise TimeoutError("Status request timed out")


def _closed(_signum, _frame):
    raise ChannelClosed()


@contextlib.contextmanager
def request_budget(watcher):
    previous = watcher._STATUS_DEADLINE
    watcher._STATUS_DEADLINE = time.monotonic() + REQUEST_SECONDS
    signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        watcher._STATUS_DEADLINE = previous


def _response_frame(response: dict) -> str:
    frame = json.dumps(response, separators=(",", ":")) + "\n"
    frame_size = len(frame.encode("utf-8"))
    if frame_size <= MAX_FRAME:
        return frame

    quotas = response.get("quotas")
    if quotas is not None:
        providers = quotas["providers"].copy()
        # Use the same JSON encoding as the frame. Only the value bytes change.
        savings = {
            name: len(json.dumps(value).encode("utf-8")) - len(b"null")
            for name, value in providers.items() if value is not None
        }
        for name in sorted(savings, key=lambda name: (-savings[name], name)):
            if savings[name] <= 0:
                break
            providers[name] = None
            frame_size -= savings[name]
            if frame_size <= MAX_FRAME:
                fitted = {**response, "quotas": {**quotas, "providers": providers}}
                return json.dumps(fitted, separators=(",", ":")) + "\n"

    return json.dumps({"version": VERSION, "id": response["id"],
                       "error": "Status response exceeds frame limit"}) + "\n"


def serve(watcher) -> int:
    """One request at a time, with immediate EOF cancellation even during work."""
    ticks = int(os.environ["HERDR_STATUS_WINDOWS_BOOT_TICKS"])
    if ticks <= 0:
        raise ValueError("Missing native Windows boot timestamp")
    boot = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
    # Match existing .NET round-trip marker exactly, including seventh digit.
    watcher._STATUS_WINDOWS_BOOT_ID = boot.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ticks % 10_000_000:07d}Z"
    transport = sys.stdout
    incoming: queue.Queue = queue.Queue(maxsize=1)
    stop = threading.Event()
    main_pid = os.getpid()
    old_term = signal.signal(signal.SIGTERM, _closed)
    old_alarm = signal.signal(signal.SIGALRM, _alarm)

    def cancel():
        if not stop.is_set():
            os.kill(main_pid, signal.SIGTERM)

    def reader():
        try:
            while not stop.is_set():
                raw = sys.stdin.buffer.readline(MAX_FRAME + 1)
                if not raw:
                    cancel()
                    return
                if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
                    cancel()
                    return
                # Queue saturation is a protocol violation, never an unbounded backlog.
                try:
                    incoming.put_nowait(raw)
                except queue.Full:
                    cancel()
                    return
        except (OSError, ValueError):
            cancel()

    thread = threading.Thread(target=reader, daemon=True)
    quota_refresher = QuotaRefresher()
    quotas_supported = None
    sequence = 0
    try:
        # The reader may already report a closed stdin while start() waits for it.
        thread.start()
        while True:
            raw = incoming.get()
            quota_refresher.raise_if_failed()
            request_id = None
            try:
                request = json.loads(raw)
                op = request.get("op") if isinstance(request, dict) else None
                if (not isinstance(request, dict) or request.get("version") != VERSION
                        or op not in {"status", "quotas"}
                        or type(request.get("id")) is not int or request["id"] < 0):
                    raise ValueError("Unsupported status protocol request")
                request_id = request["id"]
                if op == "status":
                    with request_budget(watcher), contextlib.redirect_stdout(sys.stderr):
                        payload = watcher.status_payload()
                    sequence += 1
                    response = {"version": VERSION, "id": request_id, "sequence": sequence,
                                "generated_at": datetime.now(timezone.utc).isoformat(),
                                "generated_unix_ms": int(time.time() * 1000),
                                "status": payload}
                else:
                    if quotas_supported is None:
                        # The client caches Unsupported for this session, even if Qwen is enabled later.
                        specs = _quota_fetcher_specs(_quota_tools_dir(), show_qwen=True)
                        quotas_supported = any(_quota_fetcher_path(argv).is_file() for _, argv, _ in specs)
                    if not quotas_supported:
                        raise ValueError("Unsupported status protocol request")
                    show_qwen = bool(request.get("show_qwen", False))
                    quotas = quota_refresher.snapshot(show_qwen=show_qwen)
                    sequence += 1
                    response = {"version": VERSION, "id": request_id, "sequence": sequence,
                                "generated_at": datetime.now(timezone.utc).isoformat(),
                                "generated_unix_ms": int(time.time() * 1000),
                                "quotas": quotas}
            except Exception as error:
                response = {"version": VERSION, "id": request_id,
                            "error": f"{type(error).__name__}: {error}"}
            transport.write(_response_frame(response))
            transport.flush()
    except (ChannelClosed, BrokenPipeError):
        return 0
    finally:
        stop.set()
        signal.setitimer(signal.ITIMER_REAL, 0)
        # Prevent a second EOF signal from interrupting mandatory cleanup.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            quota_refresher.stop()
        finally:
            with _children_lock:
                remaining_children = list(_children)
            for child in remaining_children:
                reap(child)
        try:
            transport.write(json.dumps({"version": VERSION, "closed": True}) + "\n")
            transport.flush()
        except (BrokenPipeError, OSError):
            pass
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGALRM, old_alarm)
