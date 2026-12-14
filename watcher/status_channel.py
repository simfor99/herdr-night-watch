"""Bounded, versioned status-only pipe server; never starts a night run."""
from __future__ import annotations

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


def _run_quota_fetcher(
    arguments: list[str],
    timeout_s: float,
    stop_event: threading.Event,
    quota_children: set[subprocess.Popen],
    quota_children_lock: threading.Lock,
) -> str | None:
    if stop_event.is_set():
        return None
    target_path = Path(arguments[1] if arguments[0] == sys.executable and len(arguments) > 1 else arguments[0])
    if not target_path.is_file():
        return None
    wrapper = "import os,signal,sys;signal.pthread_sigmask(signal.SIG_SETMASK,[]);os.execvp(sys.argv[1],sys.argv[1:])"
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", wrapper, *arguments],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    with quota_children_lock:
        if stop_event.is_set():
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            return None
        quota_children.add(child)
    try:
        stdout, _ = child.communicate(timeout=timeout_s)
        if child.returncode != 0:
            return None
        if len(stdout.encode("utf-8")) > QUOTA_MAX_STDOUT_BYTES:
            return None
        return stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    finally:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        with quota_children_lock:
            quota_children.discard(child)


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
        self._last_request_monotonic = 0.0
        self._generation = 0
        self._fetched_unix_ms: int | None = None
        self._providers: dict[str, str | None] | None = None
        self._in_flight = False
        self._quota_children_lock = threading.Lock()
        self._quota_children: set[subprocess.Popen] = set()

    def snapshot(self, *, show_qwen: bool) -> dict:
        now = time.monotonic()
        with self._lock:
            self._last_request_monotonic = now
            qwen_newly_enabled = show_qwen and not self._show_qwen
            self._show_qwen = show_qwen
            if self._thread is None and not self._stop.is_set():
                self._in_flight = True
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()
            elif qwen_newly_enabled or (
                not self._in_flight
                and self._providers is not None
                and self._fetched_unix_ms is not None
                and (time.time() * 1000.0 - self._fetched_unix_ms)
                >= self._refresh_interval * 1000.0
            ):
                self._wake.set()
            return {
                "pending": self._providers is None,
                "in_flight": self._in_flight,
                "quota_generation": self._generation,
                "fetched_unix_ms": self._fetched_unix_ms,
                "providers": dict(self._providers) if self._providers is not None else {},
            }

    def _run_once(self, show_qwen: bool) -> dict[str, str | None]:
        tools_dir = self._tools_dir if self._tools_dir is not None else _quota_tools_dir()
        specs = _quota_fetcher_specs(tools_dir, show_qwen)
        results: dict[str, str | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(specs)) as pool:
            futures = {
                pool.submit(
                    _run_quota_fetcher,
                    argv,
                    timeout_s,
                    self._stop,
                    self._quota_children,
                    self._quota_children_lock,
                ): name
                for name, argv, timeout_s in specs
            }
            for future, name in futures.items():
                try:
                    results[name] = future.result()
                except Exception:  # noqa: BLE001
                    results[name] = None
        return results

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                show_qwen = self._show_qwen
                idle_for = time.monotonic() - self._last_request_monotonic
                if self._providers is not None and idle_for > self._idle_pause:
                    self._in_flight = False
                    should_pause = True
                else:
                    self._in_flight = True
                    should_pause = False
            if should_pause:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            results = self._run_once(show_qwen)
            if self._stop.is_set():
                break
            with self._lock:
                self._providers = results
                self._generation += 1
                self._fetched_unix_ms = int(time.time() * 1000)
                self._in_flight = False
            self._wake.wait(timeout=self._refresh_interval)
            self._wake.clear()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._quota_children_lock:
            active = list(self._quota_children)
        for child in active:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.5)
        with self._quota_children_lock:
            leftover = list(self._quota_children)
        for child in leftover:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            with self._quota_children_lock:
                self._quota_children.discard(child)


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
    thread.start()
    quota_refresher = QuotaRefresher()
    sequence = 0
    try:
        while True:
            raw = incoming.get()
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
            frame = json.dumps(response, separators=(",", ":"))
            if len(frame.encode()) > MAX_FRAME:
                frame = json.dumps({"version": VERSION, "id": request_id,
                                    "error": "Status response exceeds frame limit"})
            transport.write(frame + "\n")
            transport.flush()
    except (ChannelClosed, BrokenPipeError):
        return 0
    finally:
        stop.set()
        signal.setitimer(signal.ITIMER_REAL, 0)
        # Prevent a second EOF signal from interrupting mandatory cleanup.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        quota_refresher.stop()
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
