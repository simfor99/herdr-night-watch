#!/usr/bin/env python3
"""Fail-closed night watcher for current Herdr agent work.

The default night run continuously evaluates every agent currently reported by
Herdr. It starts the quiet period only when none is working. Any uncertainty,
blocked agent, or lost Herdr connection prevents shutdown.
"""

from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen


TERMINAL_STATUSES = {"idle", "done"}
REFUSAL_STATUSES = {"blocked", "unknown"}
UNCERTAIN_STATUSES = {"unknown"}
UNCERTAIN_STATUS_RECHECK_ATTEMPTS = 2
UNCERTAIN_STATUS_RECHECK_INTERVAL_SECONDS = 3
DEFAULT_POLL_SECONDS = 1
DEFAULT_QUIET_SECONDS = 5
DEFAULT_WARNING_SECONDS = 300
MIN_WARNING_SECONDS = 10
MAX_WARNING_SECONDS = 3600
NETWORK_GRACE_SECONDS = 300
NETWORK_CHECK_INTERVAL_SECONDS = 15
BOOT_MARKER_CACHE_TTL_SECONDS = 30
# arm() records the CIM boot timestamp while the status channel derives a
# native tick-based marker for the same boot. The two sources differ in
# precision and reference moment, so equality needs a small tolerance instead
# of a plain string comparison.
BOOT_MARKER_COMPARE_TOLERANCE_SECONDS = 5
BOOT_MARKER_RETRY_INTERVAL_SECONDS = 5
BOOT_MARKER_RETRY_ATTEMPTS = 12
BOOT_MARKER_WAIT_DEADLINE_SECONDS = 60
CONFIRM_BOOT_MARKER_DEADLINE_SECONDS = min(DEFAULT_WARNING_SECONDS, 30)
STATUS_BOOT_MARKER_DEADLINE_SECONDS = 15
WINDOWS_COMMAND_TIMEOUT_SECONDS = 30
# Bound for Herdr CLI calls outside the status channel deadline: a hung
# invocation must surface as RuntimeError (retryable) instead of blocking
# the watch loop forever. Power commands deliberately run unbounded: a sleep
# call outlives the suspend duration, so a timeout would misreport a
# successful sleep as a failure. Their terminal state is already durable
# before the call.
WATCHER_COMMAND_TIMEOUT_SECONDS = 60
MIN_ABORT_TIMEOUT_SECONDS = 5
WINDOWS_PATH_SEPARATORS = ("\\", "/")
CANCEL_BOOT_MARKER_DEADLINE_SECONDS = MIN_ABORT_TIMEOUT_SECONDS
CONNECTIVITY_URLS = (
    "https://www.msftconnecttest.com/connecttest.txt",
    "https://www.gstatic.com/generate_204",
)
COMPLETION_HISTORY_LIMIT = 30
DIAGNOSTIC_HISTORY_LIMIT = 500
def windows_path_to_wsl(path: str) -> Path | None:
    """Convert an absolute Windows drive path, rejecting drive-relative input."""
    cleaned = path.strip().strip('"')
    if len(cleaned) < 3 or cleaned[1] != ":" or not cleaned[0].isalpha():
        return None
    if cleaned[2] not in WINDOWS_PATH_SEPARATORS:
        return None
    rest = cleaned[3:].replace("\\", "/").lstrip("/")
    return Path(f"/mnt/{cleaned[0].lower()}/{rest}")


def default_windows_install_log_dir() -> Path:
    env = os.environ.get("HERDR_NIGHT_WATCH_LOG_DIR")
    if env:
        return windows_path_to_wsl(env) or Path(env)
    users = Path("/mnt/c/Users")
    preferred = (os.environ.get("USER") or os.environ.get("USERNAME") or "").casefold()
    discovered: list[Path] = []
    if users.is_dir():
        try:
            children = list(users.iterdir())
        except OSError:
            children = []
        for child in children:
            apps = child / "Apps" / "HerdrNachtwaechter"
            if apps.is_dir():
                discovered.append(apps / "logs")
    discovered.sort()
    for candidate in discovered:
        if preferred and candidate.parts and candidate.parts[-4].casefold() == preferred:
            return candidate
    if len(discovered) == 1:
        return discovered[0]
    if discovered:
        raise RuntimeError(
            "Several HerdrNachtwaechter installations were found. "
            "Set HERDR_NIGHT_WATCH_LOG_DIR to the correct logs directory."
        )
    return Path("/mnt/c/Users/Public/HerdrNachtwaechter/logs")


WINDOWS_INSTALL_LOG_DIR: Path | None = None


def windows_install_log_dir() -> Path:
    """Resolve the Windows log directory only when a history operation needs it."""
    global WINDOWS_INSTALL_LOG_DIR
    if WINDOWS_INSTALL_LOG_DIR is None:
        WINDOWS_INSTALL_LOG_DIR = default_windows_install_log_dir()
    return WINDOWS_INSTALL_LOG_DIR
LIVE_MONITORING_SCOPE = "live_agents"
DEFAULT_COMPLETION_ACTION = "shutdown"
COMPLETION_ACTIONS = {"sleep", "shutdown"}
STATE_SCHEMA_VERSION = 4
_RUNTIME_BOOT_ID: str | None = None
_RUNTIME_BOOT_ID_READ_AT: float | None = None


class ShutdownAbortError(RuntimeError):
    """The Windows shutdown was accepted but could not be cancelled safely."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def windows_boot_time_from_marker(boot_id: str | None) -> datetime | None:
    """Extract the Windows boot timestamp from a composite runtime marker."""
    if not isinstance(boot_id, str) or "|windows:" not in boot_id:
        return None
    value = boot_id.split("|windows:", 1)[1].strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    # .NET's round-trip format may contain seven fractional digits while
    # Python's datetime accepts at most six. Keep any timezone suffix intact.
    prefix, separator, fractional_and_zone = value.partition(".")
    if separator:
        digit_count = 0
        while digit_count < len(fractional_and_zone) and fractional_and_zone[digit_count].isdigit():
            digit_count += 1
        fraction = fractional_and_zone[:digit_count]
        if len(fraction) > 6:
            value = f"{prefix}.{fraction[:6]}{fractional_and_zone[digit_count:]}"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def boot_markers_match(previous: str | None, current: str | None) -> bool | None:
    """Compare two composite boot markers across their marker sources.

    Returns True when both describe the same boot session, False when they
    describe different sessions, and None when the inputs cannot be compared.
    Equal WSL markers plus Windows boot timestamps within the compare
    tolerance describe the same session even when one marker came from CIM
    and the other from the native tick calculation.
    """
    if not isinstance(previous, str) or not isinstance(current, str):
        return None
    if previous == current:
        return True
    previous_wsl = previous.split("|windows:", 1)[0]
    current_wsl = current.split("|windows:", 1)[0]
    if previous_wsl != current_wsl:
        return False
    previous_boot = windows_boot_time_from_marker(previous)
    current_boot = windows_boot_time_from_marker(current)
    if previous_boot is None or current_boot is None:
        return False
    return (
        abs(previous_boot - current_boot).total_seconds()
        <= BOOT_MARKER_COMPARE_TOLERANCE_SECONDS
    )


# Only the dedicated status channel sets this budget; power commands keep their contract.
_STATUS_DEADLINE: float | None = None
_STATUS_WINDOWS_BOOT_ID: str | None = None

def state_dir() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / "herdr-night-watch"


def paths() -> tuple[Path, Path, Path, Path]:
    root = state_dir()
    return root, root / "active-run.json", root / "shutdown-warning.json", root / "watch.lock"


def wsl_boot_id() -> str | None:
    """Return the current WSL/Linux boot marker when the kernel exposes it."""
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return value or None


WINDOWS_POWERSHELL_FALLBACK_PATH = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def powershell_executable() -> str | None:
    """Resolve powershell.exe without depending on an interactive shell's PATH.

    Some interactive shells on this machine deliberately trim Windows PATH
    entries for faster command resolution, and a watcher started by Windows
    Task Scheduler gets its own minimal PATH. Either way, a bare
    "powershell.exe" plus shutil.which() can come back empty even though
    /mnt/c is mounted and PowerShell is right there. Fall back to the fixed
    WSL mount path before giving up.
    """
    configured = os.environ.get("HERDR_POWERSHELL_BIN")
    candidates = [configured, shutil.which("powershell.exe"), WINDOWS_POWERSHELL_FALLBACK_PATH]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def windows_boot_id(deadline: float | None = None) -> str | None:
    """Return Windows' last boot time when this watcher runs inside WSL."""
    if _STATUS_DEADLINE is not None and _STATUS_WINDOWS_BOOT_ID is not None:
        return _STATUS_WINDOWS_BOOT_ID
    powershell = powershell_executable()
    if not powershell:
        record_diagnostic("WINDOWS_BOOT_MARKER_UNAVAILABLE", method="powershell_not_found")
        return None
    queries = (
        (
            "cim",
            "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')",
        ),
        (
            "legacy_wmi",
            "$os=Get-WmiObject Win32_OperatingSystem; "
            "[System.Management.ManagementDateTimeConverter]::ToDateTime($os.LastBootUpTime).ToUniversalTime().ToString('o')",
        ),
    )
    for index, (method, query) in enumerate(queries):
        timeout = float(WINDOWS_COMMAND_TIMEOUT_SECONDS)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            timeout = min(timeout, max(0.1, remaining))
        try:
            result = subprocess.run(
                [
                    powershell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    query,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            record_diagnostic("WINDOWS_BOOT_MARKER_TIMEOUT", method=method)
            continue
        except (OSError, subprocess.SubprocessError):
            continue
        value = result.stdout.strip()
        if result.returncode == 0 and value:
            if index > 0:
                record_diagnostic("WINDOWS_BOOT_MARKER_FALLBACK", method=method)
            return value
    record_diagnostic("WINDOWS_BOOT_MARKER_UNAVAILABLE")
    return None


def runtime_boot_id(force: bool = False, deadline: float | None = None) -> str | None:
    """Return a cached boot marker, or refresh it for safety-critical paths."""
    global _RUNTIME_BOOT_ID, _RUNTIME_BOOT_ID_READ_AT
    wsl_marker = wsl_boot_id()
    if not wsl_marker:
        return None

    now = time.monotonic()
    if (
        not force
        and _RUNTIME_BOOT_ID is not None
        and _RUNTIME_BOOT_ID_READ_AT is not None
        and now - _RUNTIME_BOOT_ID_READ_AT < BOOT_MARKER_CACHE_TTL_SECONDS
    ):
        return _RUNTIME_BOOT_ID

    cache_path = state_dir() / "boot-marker-cache.json"
    if not force:
        try:
            cached = load_json(cache_path)
        except (OSError, ValueError):
            cached = None
        cached_at = cached.get("cached_at") if cached else None
        if (
            cached
            and cached.get("wsl_boot_id") == wsl_marker
            and isinstance(cached.get("runtime_boot_id"), str)
            and isinstance(cached_at, (int, float))
            and 0 <= time.time() - cached_at < BOOT_MARKER_CACHE_TTL_SECONDS
        ):
            _RUNTIME_BOOT_ID = cached["runtime_boot_id"]
            _RUNTIME_BOOT_ID_READ_AT = now
            return _RUNTIME_BOOT_ID

    windows_marker = windows_boot_id(deadline=deadline)
    if not windows_marker:
        return None
    _RUNTIME_BOOT_ID = f"wsl:{wsl_marker}|windows:{windows_marker}"
    _RUNTIME_BOOT_ID_READ_AT = now
    try:
        write_json(
            cache_path,
            {
                "cached_at": time.time(),
                "runtime_boot_id": _RUNTIME_BOOT_ID,
                "wsl_boot_id": wsl_marker,
            },
        )
    except OSError:
        pass
    return _RUNTIME_BOOT_ID


def reset_stale_run_after_restart(
    force: bool = False,
    current_boot_id: str | None = None,
    boot_marker_deadline: float | None = None,
) -> bool:
    """Finish an armed run left behind by a Windows/WSL restart.

    The shutdown process can terminate the watcher before it writes its final
    outcome. A new kernel boot must never inherit that incomplete run and its
    pending warning file.
    """
    _, state_path, warning_path, _ = paths()
    if current_boot_id is None:
        current_boot_id = runtime_boot_id(force=force, deadline=boot_marker_deadline)
    if not current_boot_id:
        return False
    completed_run_id: str | None = None
    with completion_lock():
        state = load_json(state_path)
        if not state:
            return False
        previous_boot_id = state.get("boot_id")
        if state.get("outcome"):
            # Completion history is already persisted separately. Once the
            # machine has booted again, the previous finished run must no
            # longer be exposed as the current night-watch state.
            completed_at = parse_time(state.get("finished_at")) or parse_time(
                state.get("armed_at")
            )
            current_windows_boot = windows_boot_time_from_marker(current_boot_id)
            completed_before_current_boot = bool(
                completed_at
                and current_windows_boot
                and completed_at < current_windows_boot
            )
            if (previous_boot_id and boot_markers_match(previous_boot_id, current_boot_id) is not True) or (
                not previous_boot_id and completed_before_current_boot
            ):
                completed_run_id = str(state.get("run_id", "unknown"))
                state_path.unlink(missing_ok=True)
                warning_path.unlink(missing_ok=True)
            else:
                return False
        if completed_run_id is None:
            reset_reason: str | None = None
            if previous_boot_id and boot_markers_match(previous_boot_id, current_boot_id) is not True:
                reset_reason = "boot_id_changed"
            elif not previous_boot_id:
                # Runs created by watcher schema 3 predate persisted boot markers.
                # Only clear them when their armed time is demonstrably before the
                # current Windows boot. This keeps a normal watcher restart on the
                # same machine from cancelling a still-valid legacy run.
                armed_at = parse_time(state.get("armed_at"))
                current_windows_boot = windows_boot_time_from_marker(current_boot_id)
                if armed_at and current_windows_boot and armed_at < current_windows_boot:
                    reset_reason = "legacy_state_after_reboot"
            if not reset_reason:
                return False

            run_id = str(state.get("run_id", "unknown"))
            state["outcome"] = "reset_after_restart"
            state["finished_at"] = iso_now()
            state["detail"] = "night watch reset after WSL/Windows restart"
            state["reset_reason"] = reset_reason
            write_json(state_path, state)
            warning_path.unlink(missing_ok=True)
            try:
                record_cancellation("system_restart", run_id)
            except (OSError, UnicodeError, csv.Error) as error:
                log(f"CANCELLATION HISTORY ERROR {error}")
            log(
                f"RESET run={run_id} reason={state['reset_reason']} "
                "active night watch was cleared after restart"
            )
    if completed_run_id is not None:
        log(
            f"RESET completed run={completed_run_id} after WSL/Windows restart; "
            "current night watch state cleared"
        )
        return True
    return True


def wait_for_runtime_boot_id(deadline_seconds: float = BOOT_MARKER_WAIT_DEADLINE_SECONDS) -> str:
    """Wait for both boot markers without exceeding one monotonic deadline."""
    deadline = time.monotonic() + max(0.0, float(deadline_seconds))
    for attempt in range(BOOT_MARKER_RETRY_ATTEMPTS):
        if time.monotonic() >= deadline:
            break
        boot_id = runtime_boot_id(force=True, deadline=deadline)
        if boot_id:
            return boot_id
        remaining = deadline - time.monotonic()
        if attempt + 1 < BOOT_MARKER_RETRY_ATTEMPTS and remaining > 0:
            log(
                "Complete WSL/Windows boot marker unavailable; "
                f"waiting {min(BOOT_MARKER_RETRY_INTERVAL_SECONDS, remaining):.1f} seconds before retry"
            )
            time.sleep(min(BOOT_MARKER_RETRY_INTERVAL_SECONDS, remaining))
    raise RuntimeError(
        "Complete WSL/Windows boot marker unavailable; refusing to continue the night watch"
    )


def confirmation_boot_marker_deadline_seconds() -> float:
    """Keep confirmation boot-marker refresh inside the active warning window."""
    _, _, warning_path, _ = paths()
    try:
        warning = load_json(warning_path)
        cancelable_until = parse_time(warning.get("cancelable_until")) if warning else None
    except (OSError, UnicodeError, ValueError):
        cancelable_until = None
    except TypeError:
        cancelable_until = None
    if cancelable_until is None:
        return CONFIRM_BOOT_MARKER_DEADLINE_SECONDS
    remaining = max(0.0, (cancelable_until - utc_now()).total_seconds())
    return min(CONFIRM_BOOT_MARKER_DEADLINE_SECONDS, remaining)


def completion_lock_path() -> Path:
    root, _, _, _ = paths()
    return root / "completion.lock"


_COMPLETION_LOCK_DEPTH = 0


@contextmanager
def completion_lock() -> Any:
    """Serialize cancel, confirmation, and the irreversible completion step.

    Reentrant within the same process: a nested acquisition (for example a
    connectivity refresh inside the final completion step) only increases the
    depth instead of deadlocking on a second flock for the same file.
    """
    global _COMPLETION_LOCK_DEPTH
    if _COMPLETION_LOCK_DEPTH > 0:
        _COMPLETION_LOCK_DEPTH += 1
        try:
            yield
        finally:
            _COMPLETION_LOCK_DEPTH -= 1
        return
    path = completion_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as lock:
        if _STATUS_DEADLINE is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            deadline = min(_STATUS_DEADLINE, time.monotonic() + 2)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Status reconciliation lock is busy")
                    time.sleep(0.02)
        try:
            _COMPLETION_LOCK_DEPTH = 1
            yield
        finally:
            _COMPLETION_LOCK_DEPTH = 0
            fcntl.flock(lock, fcntl.LOCK_UN)


def settings_path() -> Path:
    return state_dir() / "settings.json"


def completion_action(value: object) -> str:
    return value if isinstance(value, str) and value in COMPLETION_ACTIONS else DEFAULT_COMPLETION_ACTION


def warning_seconds(value: object) -> int:
    return value if isinstance(value, int) and MIN_WARNING_SECONDS <= value <= MAX_WARNING_SECONDS else DEFAULT_WARNING_SECONDS


def settings() -> dict[str, Any]:
    return load_json(settings_path()) or {}


def preferred_completion_action() -> str:
    return completion_action(settings().get("completion_action"))


def preferred_warning_seconds() -> int:
    return warning_seconds(settings().get("warning_seconds"))


def set_completion_action(action: str) -> int:
    if action not in COMPLETION_ACTIONS:
        raise RuntimeError("Unsupported completion action.")
    reset_stale_run_after_restart(
        force=True,
        boot_marker_deadline=time.monotonic() + STATUS_BOOT_MARKER_DEADLINE_SECONDS,
    )
    _, state_path, _, _ = paths()
    state = load_json(state_path)
    if state and not state.get("outcome"):
        raise RuntimeError("Stop the active night watch before changing its completion action.")
    next_settings = settings()
    next_settings["completion_action"] = action
    write_json(settings_path(), next_settings)
    log(f"SETTINGS completion_action={action}")
    return 0


def set_warning_seconds(seconds: int) -> int:
    if not MIN_WARNING_SECONDS <= seconds <= MAX_WARNING_SECONDS:
        raise RuntimeError(
            f"Warning seconds must be between {MIN_WARNING_SECONDS} and {MAX_WARNING_SECONDS}."
        )
    reset_stale_run_after_restart(
        force=True,
        boot_marker_deadline=time.monotonic() + STATUS_BOOT_MARKER_DEADLINE_SECONDS,
    )
    _, state_path, _, _ = paths()
    state = load_json(state_path)
    if state and not state.get("outcome"):
        raise RuntimeError("Stop the active night watch before changing its warning seconds.")
    next_settings = settings()
    next_settings["warning_seconds"] = seconds
    write_json(settings_path(), next_settings)
    log(f"SETTINGS warning_seconds={seconds}")
    return 0


def log(message: str) -> None:
    root, _, _, _ = paths()
    root.mkdir(parents=True, exist_ok=True)
    line = f"{iso_now()} {message}"
    print(line, flush=True)
    with (root / "watch.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    record_diagnostic(message)


def record_diagnostic(message: str, **details: object) -> None:
    """Write a bounded, machine-readable incident trail for later diagnosis."""
    root, _, _, _ = paths()
    path = root / "diagnostics.jsonl"
    event, _, remainder = message.partition(" ")
    entry: dict[str, object] = {
        "timestamp": iso_now(),
        "event": event,
        "message": remainder or message,
        "pid": os.getpid(),
        **details,
    }
    try:
        rows: list[str] = []
        if path.exists():
            rows = path.read_text(encoding="utf-8").splitlines()[-(DIAGNOSTIC_HISTORY_LIMIT - 1):]
        rows.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))
        temporary = path.with_suffix(".tmp")
        temporary.write_text("\n".join(rows) + "\n", encoding="utf-8")
        temporary.replace(path)
    except (OSError, UnicodeError) as error:
        print(f"{iso_now()} DIAGNOSTIC LOG ERROR {error}", file=sys.stderr, flush=True)


def record_completion(action: str, trigger: str, run_id: str) -> None:
    """Keep the latest 30 actual Windows completion requests beside the installed app."""
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    action_label = "Energiesparmodus angefordert" if action == "sleep" else "Herunterfahren angefordert"
    trigger_label = {
        "agents_finished": "Herdr-Agenten fertig",
        "network_unavailable": "Internet seit 5 Minuten nicht erreichbar",
        "confirmed": "Sofortbestätigung",
    }.get(trigger, trigger)
    try:
        path = windows_install_log_dir() / "completion-history.csv"
        rows: list[dict[str, str]] = []
        if path.exists():
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter=";"))
        rows = rows[-(COMPLETION_HISTORY_LIMIT - 1):]
        rows.append(
            {
                "Datum und Uhrzeit": timestamp,
                "Aktion": action_label,
                "Auslöser": trigger_label,
                "Lauf-ID": run_id,
            }
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["Datum und Uhrzeit", "Aktion", "Auslöser", "Lauf-ID"],
                delimiter=";",
            )
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)
        log(f"COMPLETION HISTORY action={action} trigger={trigger} path={path}")
    except (OSError, UnicodeError, ValueError, RuntimeError, csv.Error) as error:
        log(f"COMPLETION HISTORY ERROR {error}")
        raise RuntimeError(f"Completion history could not be persisted: {error}") from error


def record_cancellation(source: str, run_id: str) -> None:
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    try:
        path = windows_install_log_dir() / "cancellation-history.csv"
        rows: list[dict[str, str]] = []
        if path.exists():
            with path.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter=";"))
        rows = rows[-(COMPLETION_HISTORY_LIMIT - 1):]
        rows.append(
            {
                "Datum und Uhrzeit": timestamp,
                "Auslöser": source,
                "Lauf-ID": run_id,
            }
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["Datum und Uhrzeit", "Auslöser", "Lauf-ID"],
                delimiter=";",
            )
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)
        log(f"CANCELLATION HISTORY source={source} path={path}")
    except (OSError, UnicodeError, ValueError, RuntimeError, csv.Error) as error:
        log(f"CANCELLATION HISTORY ERROR {error}")


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def active_run(run_id: str) -> dict[str, Any] | None:
    """Return the currently armed matching run, never a stale in-memory copy."""
    _, state_path, _, _ = paths()
    state = load_json(state_path)
    if not state or state.get("run_id") != run_id or state.get("outcome"):
        return None
    return state


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def completed_detail(error: subprocess.TimeoutExpired, arguments: list[str]) -> str:
    """Extract readable partial output from a timed-out command."""
    for value in (error.stderr, error.stdout):
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        if value and value.strip():
            return value.strip()[:200]
    return f"no output from {' '.join(arguments[:3])}"


def run_command(arguments: list[str]) -> str:
    if _STATUS_DEADLINE is None:
        try:
            completed = subprocess.run(
                arguments,
                text=True,
                capture_output=True,
                check=False,
                timeout=float(WATCHER_COMMAND_TIMEOUT_SECONDS),
            )
        except subprocess.TimeoutExpired as error:
            detail = completed_detail(error, arguments)
            raise RuntimeError(f"{' '.join(arguments[:3])} timed out after {WATCHER_COMMAND_TIMEOUT_SECONDS}s: {detail}") from error
    else:
        from status_channel import run_bounded
        completed = run_bounded(arguments, _STATUS_DEADLINE)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"{' '.join(arguments[:3])} failed: {detail}")
    return completed.stdout


def herdr_executable() -> str:
    """Resolve Herdr without depending on an interactive shell profile.

    Windows Task Scheduler starts WSL with a minimal PATH, which normally does
    not include ~/.local/bin even though that is Herdr's standard install path.
    """
    configured = os.environ.get("HERDR_BIN")
    candidates = [configured, shutil.which("herdr"), str(Path.home() / ".local" / "bin" / "herdr")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("Herdr CLI is not available in this WSL distribution.")


def herdr_command(*arguments: str) -> list[str]:
    return [herdr_executable(), *arguments]


def run_json(arguments: list[str]) -> dict[str, Any]:
    output = run_command(arguments).strip()
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Herdr returned invalid JSON: {error}") from error


def verify_herdr() -> None:
    output = run_command(herdr_command("status", "server"))
    if "status: running" not in output or "compatible: yes" not in output:
        raise RuntimeError("Herdr server is not running or the CLI is incompatible.")


def list_agents() -> list[dict[str, Any]]:
    payload = run_json(herdr_command("agent", "list"))
    agents = payload.get("result", {}).get("agents")
    if not isinstance(agents, list):
        raise RuntimeError("Herdr agent list did not contain agents.")
    return agents


HEADLESS_AGENT_BINS = frozenset({"claude", "ccglm", "agy", "codex"})
HEADLESS_PREFIX_WRAPPERS = frozenset({"env", "timeout", "with-memory-bulkhead", "systemd-run"})
HEADLESS_INTERPRETERS = frozenset({"bash", "sh", "zsh", "node", "python3", "python"})
HEADLESS_WRAPPER_BINS = HEADLESS_PREFIX_WRAPPERS | HEADLESS_INTERPRETERS
HEADLESS_WRAPPER_VALUE_OPTIONS = frozenset({
    "-u", "--unset", "-S", "-C", "--chdir", "-s", "--signal", "-k", "--kill-after",
    "--role", "--mem", "--memory", "--timeout", "--unit", "--slice", "--property", "-p",
})
HEADLESS_CODEX_VALUE_OPTIONS = frozenset({
    "-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox",
    "-a", "--ask-for-approval", "-C", "--cd", "-i", "--image", "--add-dir",
    "--enable", "--disable", "--color", "--output-schema", "--output-last-message",
})
HEADLESS_DURATION_RE = re.compile(r"^\d+(\.\d+)?[smhd]?$")
HEADLESS_FLAGS = frozenset({"-p", "--print"})
HEADLESS_PANE_ENV_KEY = "HERDR_PANE_ID"
HEADLESS_MAX_ANCESTOR_STEPS = 64
DEFAULT_PROC_ROOT = Path("/proc")


def _read_proc_argv(pid_dir: Path) -> list[str]:
    raw = (pid_dir / "cmdline").read_bytes()
    if not raw:
        return []
    return raw.rstrip(b"\0").decode("utf-8", "replace").split("\0")


def _headless_wrapped_program(argv: list[str]) -> int | None:
    if not argv:
        return None
    base = os.path.basename(argv[0])
    if base not in HEADLESS_WRAPPER_BINS:
        return 0
    skip_next = False
    for idx in range(1, len(argv)):
        tok = argv[idx]
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            if base in HEADLESS_PREFIX_WRAPPERS:
                return idx + 1 if idx + 1 < len(argv) else None
            continue
        if tok in HEADLESS_WRAPPER_VALUE_OPTIONS:
            skip_next = True
            continue
        if tok.startswith("-") or "=" in tok or HEADLESS_DURATION_RE.match(tok):
            continue
        return idx
    return None


def _headless_codex_subcommand(argv: list[str], idx: int) -> str | None:
    j = idx + 1
    while j < len(argv):
        tok = argv[j]
        if tok in HEADLESS_CODEX_VALUE_OPTIONS:
            j += 2
            continue
        if tok.startswith("-"):
            j += 1
            continue
        return tok
    return None


def is_headless_agent_argv(argv: list[str]) -> bool:
    """True when argv invokes a headless agent CLI (claude/ccglm/agy -p|--print, codex exec)."""
    idx = _headless_wrapped_program(argv)
    if idx is None:
        return False
    program = os.path.basename(argv[idx])
    if program not in HEADLESS_AGENT_BINS:
        return False
    if program == "codex":
        return _headless_codex_subcommand(argv, idx) == "exec"
    return any(tok in HEADLESS_FLAGS for tok in argv[idx + 1:])


def _read_proc_ppid(pid_dir: Path) -> int | None:
    try:
        text = (pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        fields = text.rsplit(")", 1)[1].split()
        return int(fields[1])
    except (OSError, IndexError, ValueError):
        return None


def _read_proc_pane_id(pid_dir: Path) -> str | None:
    raw = (pid_dir / "environ").read_bytes()
    prefix = HEADLESS_PANE_ENV_KEY.encode() + b"="
    for item in raw.split(b"\0"):
        if item.startswith(prefix):
            return item.split(b"=", 1)[1].decode("utf-8", "replace") or None
    return None


def _has_matched_headless_ancestor(ppid: int | None, matched: dict[int, int | None], root: Path) -> bool:
    current = ppid
    for _ in range(HEADLESS_MAX_ANCESTOR_STEPS):
        if current is None or current <= 1:
            return False
        if current in matched:
            return True
        current = _read_proc_ppid(root / str(current))
    return False


def count_headless_background_agents(
    working_pane_ids: set[str], proc_root: Path | None = None, *, strict: bool = False
) -> int | None:
    """Count running headless agent processes not already represented by a working Herdr pane.

    Deduplicates wrapper/child process chains (counts only the topmost matching process).
    When `strict=True` (used by the fail-closed night-watch guard), an unreadable proc root
    returns `None` so callers refuse completion instead of assuming zero background work.
    If a matched process's `environ` cannot be read (e.g. PermissionError while still alive),
    it is counted conservatively instead of silently skipped; only exited processes
    (FileNotFoundError / ProcessLookupError) are skipped.
    """
    env_root = os.environ.get("HERDR_NIGHT_WATCH_PROC_ROOT")
    root = proc_root if proc_root is not None else (Path(env_root) if env_root else DEFAULT_PROC_ROOT)
    try:
        entries = list(root.iterdir())
    except OSError:
        return None if strict else 0

    matched: dict[int, int | None] = {}
    for pid_dir in entries:
        if not pid_dir.name.isdigit():
            continue
        try:
            argv = _read_proc_argv(pid_dir)
        except OSError:
            continue
        if is_headless_agent_argv(argv):
            matched[int(pid_dir.name)] = _read_proc_ppid(pid_dir)

    alive_matched: dict[int, tuple[int | None, str | None]] = {}
    for pid, ppid in matched.items():
        try:
            pane = _read_proc_pane_id(root / str(pid))
        except (FileNotFoundError, ProcessLookupError):
            continue  # Process exited between cmdline and environ read.
        except OSError:
            pane = None  # Fail-closed: alive headless agent with unreadable environ still counts.
        alive_matched[pid] = (ppid, pane)

    count = 0
    for pid, (ppid, pane) in alive_matched.items():
        if _has_matched_headless_ancestor(ppid, alive_matched, root):
            continue
        if pane is not None and pane in working_pane_ids:
            continue
        count += 1
    return count


def _working_pane_ids(agents: list[dict[str, Any]]) -> set[str]:
    return {
        pane_id
        for agent in agents
        if agent.get("agent_status") == "working"
        for pane_id in (agent.get("pane_id"),)
        if isinstance(pane_id, str) and pane_id
    }


ATTENTION_ITEM_LIMIT = 8
TREE_PREFIXES = ("├─", "╰─", "│", "└")
ATTENTION_CHIEF_TAB_RE = re.compile(
    r"^(?:architekt(?:-\d+)?|senior-architekt|eskalations-architekt|mother-v\d+|c1(?:[^a-z0-9].*)?)$"
)
ATTENTION_WORKER_TAB_RE = re.compile(
    r"^(?:bauer(?:-\d+)?|zweitmeinung|kontrolleur|endabnahme|worker(?:-\d+)?|c[2-8](?:[^a-z0-9].*)?)$"
)


def normalize_label(raw: str) -> str:
    """Führende Nicht-Buchstaben/Ziffern (Emojis, Variation Selectors, ZWJ, NBSP, Satzzeichen) entfernen."""
    text = raw or ""
    index = 0
    while index < len(text) and not text[index].isalnum():
        index += 1
    return text[index:].strip().casefold()


def classify_attention(agent: dict[str, Any], workspace_label: str, tab_label: str, known: bool) -> str:
    """'A' = Aufmerksamkeit (Chef oder unbekannt), 'B' = Zuarbeiter. Unbekannt bleibt immer A (fail-open)."""
    if not known:
        return "A"
    tree = workspace_label.lstrip().startswith(TREE_PREFIXES)
    tab_key = normalize_label(tab_label)
    if not tree and ATTENTION_CHIEF_TAB_RE.fullmatch(tab_key):
        return "A"
    tokens = agent.get("tokens") or {}
    if isinstance(tokens, dict) and (tokens.get("subordinate_worker") == "1" or tokens.get("supervisor_pane_id")):
        return "B"
    if tree or ATTENTION_WORKER_TAB_RE.fullmatch(tab_key):
        return "B"
    return "A"


def snapshot_inputs() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Ein einziger `herdr api snapshot`-Aufruf. Jeder Formfehler wirft RuntimeError (Fallback folgt)."""
    payload = run_json(herdr_command("api", "snapshot"))
    result = payload.get("result") if isinstance(payload, dict) else None
    snapshot = result.get("snapshot") if isinstance(result, dict) else None
    if not isinstance(snapshot, dict):
        raise RuntimeError("Herdr api snapshot has no snapshot object.")
    parts = []
    for key in ("agents", "tabs", "workspaces"):
        value = snapshot.get(key)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise RuntimeError(f"Herdr api snapshot field {key} is missing or malformed.")
        parts.append(value)
    _validate_snapshot_field_types(parts[0], parts[1], parts[2])
    return parts[0], parts[1], parts[2]


def _validate_snapshot_field_types(
    agents: list[dict[str, Any]], tabs: list[dict[str, Any]], workspaces: list[dict[str, Any]]
) -> None:
    """Prüft nur die Felder, die die Aufmerksamkeitsauswertung nutzt. Ein Formfehler wird zum Legacy-Fallback.

    Ein String als completion_seq bestünde die Listenprüfung, würde aber beim Sortieren mit TypeError
    außerhalb des Fallbacks abbrechen und die Statusausgabe verhindern.
    """
    for agent in agents:
        seq = agent.get("completion_seq")
        if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool)):
            raise RuntimeError("Herdr api snapshot agent completion_seq is malformed.")
        status = agent.get("agent_status")
        if status is not None and not isinstance(status, str):
            raise RuntimeError("Herdr api snapshot agent_status is malformed.")
        _require_text_or_none(agent, ("pane_id", "tab_id", "workspace_id"))
    for tab in tabs:
        _require_text_or_none(tab, ("tab_id", "workspace_id", "label"))
    for workspace in workspaces:
        _require_text_or_none(workspace, ("workspace_id", "label"))
        status = workspace.get("agent_status")
        if status is not None and not isinstance(status, str):
            raise RuntimeError("Herdr api snapshot workspace agent_status is malformed.")
        number = workspace.get("number")
        if number is not None and (not isinstance(number, int) or isinstance(number, bool)):
            raise RuntimeError("Herdr api snapshot workspace number is malformed.")


def _require_text_or_none(entry: dict[str, Any], keys: tuple[str, ...]) -> None:
    """IDs dienen als Dictionary-Schlüssel: nur Text oder fehlend. Listen sind unhashbar und würden außerhalb des Fallbacks brechen."""
    for key in keys:
        value = entry.get(key)
        if value is not None and not isinstance(value, str):
            raise RuntimeError(f"Herdr api snapshot field {key} is malformed.")


def _workspace_number(workspace: dict[str, Any]) -> int | None:
    number = workspace.get("number")
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    return None


def _supervisor_pane_id(agent: dict[str, Any]) -> str | None:
    tokens = agent.get("tokens")
    if not isinstance(tokens, dict):
        return None
    supervisor = tokens.get("supervisor_pane_id")
    return supervisor if isinstance(supervisor, str) and supervisor else None


def _build_workspace_cluster_roots(workspaces: list[dict[str, Any]]) -> dict[str, str]:
    """Ordnet jeden Workspace seinem Team-Cluster zu (Root-Workspace plus eingerückte Baum-Kinder).

    Die Reihenfolge folgt `number`; fehlt sie, bleibt die Listenposition als stabiler Tiebreak. Einträge ohne
    gültige `workspace_id` werden übersprungen, damit der aktuelle Root nie auf None kippt.
    """
    ordered: list[tuple[tuple[bool, int, int], dict[str, Any], str]] = []
    for idx, ws in enumerate(workspaces):
        ws_id = ws.get("workspace_id")
        if not isinstance(ws_id, str) or not ws_id:
            continue
        number = _workspace_number(ws)
        ordered.append(((number is None, number or 0, idx), ws, ws_id))
    ordered.sort(key=lambda entry: entry[0])

    cluster_root_by_ws: dict[str, str] = {}
    current_root: str | None = None
    for _, ws, ws_id in ordered:
        if (ws.get("label") or "").lstrip().startswith(TREE_PREFIXES):
            cluster_root_by_ws[ws_id] = current_root or ws_id
        else:
            current_root = ws_id
            cluster_root_by_ws[ws_id] = ws_id
    return cluster_root_by_ws


def _find_active_working_roots(
    agents: list[dict[str, Any]], workspaces: list[dict[str, Any]], cluster_root_by_ws: dict[str, str]
) -> set[str]:
    """Cluster-Roots, in denen gerade Arbeit läuft.

    Herdr meldet bei gemischten Tabs für den Workspace "done", weil Done dort Working schlägt. Arbeit zählt deshalb
    auf drei Wegen: Workspace-Status, Agent-Status im Cluster und die transitive supervisor_pane_id-Kette
    flacher Worker. Die Kette ist durch `visited` gegen Zyklen abgesichert.
    """
    active: set[str] = set()

    def mark(ws_id: Any) -> None:
        if isinstance(ws_id, str) and ws_id:
            active.add(cluster_root_by_ws.get(ws_id, ws_id))

    agent_by_pane: dict[str, dict[str, Any]] = {}
    for agent in agents:
        pane_id = agent.get("pane_id")
        if isinstance(pane_id, str) and pane_id:
            agent_by_pane[pane_id] = agent

    for ws in workspaces:
        if ws.get("agent_status") == "working":
            mark(ws.get("workspace_id"))
    for agent in agents:
        if agent.get("agent_status") != "working":
            continue
        mark(agent.get("workspace_id"))
        visited: set[str] = set()
        supervisor_pane = _supervisor_pane_id(agent)
        while supervisor_pane and supervisor_pane not in visited:
            visited.add(supervisor_pane)
            supervisor_agent = agent_by_pane.get(supervisor_pane)
            supervisor_ws_id = supervisor_agent.get("workspace_id") if supervisor_agent else None
            if not supervisor_ws_id:
                prefix = supervisor_pane.split(":", 1)[0]
                if prefix in cluster_root_by_ws:
                    supervisor_ws_id = prefix
            mark(supervisor_ws_id)
            if supervisor_agent is None:
                break
            supervisor_pane = _supervisor_pane_id(supervisor_agent)
    return active


def build_attention_summary(
    agents: list[dict[str, Any]],
    tabs: list[dict[str, Any]],
    workspaces: list[dict[str, Any]],
    *,
    background_working: int = 0,
) -> dict[str, Any]:
    tab_label_by_id = {tab.get("tab_id"): tab.get("label") or "" for tab in tabs if tab.get("tab_id")}
    workspace_label_by_id = {ws.get("workspace_id"): ws.get("label") or "" for ws in workspaces if ws.get("workspace_id")}
    statuses = [agent.get("agent_status") for agent in agents]
    bg = max(0, int(background_working))
    summary: dict[str, Any] = {
        "available": True,
        "total": len(agents) + bg,
        "working": sum(status == "working" for status in statuses) + bg,
        "background_working": bg,
        "idle": sum(status == "idle" for status in statuses),
        "done": sum(status == "done" for status in statuses),
        "blocked": sum(status == "blocked" for status in statuses),
        "unknown": sum(status == "unknown" for status in statuses),
        "attention_available": True,
    }
    # Herdr zeigt einen blauen Workspace-Punkt nur, wenn der Workspace selbst "done" ist. Done hat dabei Vorrang
    # vor Working (herdr/src/workspace/aggregate.rs), ein Workspace mit arbeitendem Tab kann also trotzdem "done"
    # melden. Fertige Tabs in Clustern mit laufender Arbeit (eigener Tab, Kind-Workspace oder Worker über
    # supervisor_pane_id) werden deshalb unterdrückt. Ohne laufende Arbeit spiegelt "Für dich" die blauen Punkte:
    # pro Workspace höchstens ein fertiger Tab, und nur wenn der Workspace blau ist.
    workspace_status_by_id = {ws.get("workspace_id"): ws.get("agent_status") for ws in workspaces if ws.get("workspace_id")}
    cluster_root_by_ws = _build_workspace_cluster_roots(workspaces)
    active_working_roots = _find_active_working_roots(agents, workspaces, cluster_root_by_ws)
    attention_done = attention_blocked = suppressed_done = suppressed_blocked = suppressed_unknown = 0
    attention_items: list[dict[str, Any]] = []
    blue_done_by_workspace: dict[Any, list[dict[str, Any]]] = {}
    for agent in agents:
        status = agent.get("agent_status")
        workspace_id = agent.get("workspace_id")
        tab_id = agent.get("tab_id")
        known = workspace_id in workspace_label_by_id and tab_id in tab_label_by_id
        workspace_label = workspace_label_by_id.get(workspace_id, "")
        tab_label = tab_label_by_id.get(tab_id, "")
        if classify_attention(agent, workspace_label, tab_label, known) == "A":
            item = {
                "workspace": workspace_label,
                "tab": tab_label,
                "status": status,
                "_seq": agent.get("completion_seq") or 0,
            }
            if status == "done":
                root_ws_id = cluster_root_by_ws.get(workspace_id, workspace_id) if workspace_id else None
                workspace_status = workspace_status_by_id.get(workspace_id) if known else None
                if root_ws_id and root_ws_id in active_working_roots:
                    suppressed_done += 1  # Team oder Cluster arbeitet noch
                elif workspace_status is None:
                    attention_done += 1  # unbekannter Workspace-Status: Fail-open wie bisher
                    attention_items.append(item)
                elif workspace_status == "done":
                    blue_done_by_workspace.setdefault(workspace_id, []).append(item)
                else:
                    suppressed_done += 1  # orangener Punkt: kein blauer Punkt in Herdr
            elif status == "blocked":
                attention_blocked += 1
                attention_items.append(item)
        else:
            if status == "done":
                suppressed_done += 1
            elif status == "blocked":
                suppressed_blocked += 1
            elif status == "unknown":
                suppressed_unknown += 1
    for candidates in blue_done_by_workspace.values():
        candidates.sort(key=lambda item: -item["_seq"])
        newest, *others = candidates
        attention_done += 1  # genau ein blauer Workspace-Punkt
        attention_items.append(newest)
        suppressed_done += len(others)
    attention_items.sort(key=lambda item: (item["status"] != "blocked", -item["_seq"]))
    summary.update({
        "attention_done": attention_done,
        "attention_blocked": attention_blocked,
        "attention_total": attention_done + attention_blocked,
        "suppressed_done": suppressed_done,
        "suppressed_blocked": suppressed_blocked,
        "suppressed_unknown": suppressed_unknown,
        "attention_items": [
            {"workspace": item["workspace"], "tab": item["tab"], "status": item["status"]}
            for item in attention_items[:ATTENTION_ITEM_LIMIT]
        ],
    })
    return summary


def legacy_agent_summary() -> dict[str, Any]:
    """Bisheriger Pfad über `agent list`; dient nur als Fallback ohne Aufmerksamkeitsdaten."""
    try:
        agents = list_agents()
    except RuntimeError as error:
        return {"available": False, "detail": str(error)}
    statuses = [agent.get("agent_status") for agent in agents]
    bg = count_headless_background_agents(_working_pane_ids(agents))
    return {
        "available": True,
        "total": len(agents) + bg,
        "working": sum(status == "working" for status in statuses) + bg,
        "background_working": bg,
        "idle": sum(status == "idle" for status in statuses),
        "done": sum(status == "done" for status in statuses),
        "blocked": sum(status == "blocked" for status in statuses),
        "unknown": sum(status == "unknown" for status in statuses),
    }


def live_agent_summary() -> dict[str, Any]:
    """Return a display-only Herdr summary without affecting safety decisions.

    Ein atomarer Snapshot liefert Zähler und Aufmerksamkeit. Jeder Fehler oder unvollständige Shape fällt
    auf den bisherigen `agent list`-Pfad zurück, ohne Aufmerksamkeitsdaten (attention_available false).
    """
    try:
        agents, tabs, workspaces = snapshot_inputs()
    except RuntimeError:
        summary = legacy_agent_summary()
        summary["attention_available"] = False
        return summary
    bg = count_headless_background_agents(_working_pane_ids(agents))
    return build_attention_summary(agents, tabs, workspaces, background_working=bg)


def internet_available() -> bool:
    """Require at least one independent connectivity endpoint to answer."""
    for url in CONNECTIVITY_URLS:
        try:
            request = Request(url, headers={"User-Agent": "Herdr-Nachtwaechter/1.0"})
            with urlopen(request, timeout=4) as response:
                if 200 <= response.status < 500:
                    return True
        except (OSError, URLError):
            continue
    return False


class ConnectivityMonitor:
    def __init__(self) -> None:
        self.last_checked_at = 0.0
        self.available = True

    def refresh(self, state: dict[str, Any]) -> bool:
        if time.monotonic() - self.last_checked_at < NETWORK_CHECK_INTERVAL_SECONDS:
            return self.available
        self.last_checked_at = time.monotonic()
        self.available = internet_available()
        offline_since = parse_time(state.get("network_unavailable_since"))
        if self.available != (offline_since is not None):
            # Field already matches availability; nothing to persist.
            return self.available
        # A concurrent confirmation recheck may have written the run state
        # (for example the withdrawn_warning_id marker). Reload the current
        # file, change only the network field, and sync the caller's dict so
        # a stale snapshot can never overwrite the marker again.
        with completion_lock():
            current = load_json(paths()[1])
            if not current or current.get("run_id") != state.get("run_id"):
                return self.available
            current_offline_since = parse_time(current.get("network_unavailable_since"))
            if self.available != (current_offline_since is not None):
                # Another writer already reconciled the transition.
                state.clear()
                state.update(current)
                return self.available
            current["network_unavailable_since"] = None if self.available else iso_now()
            state.clear()
            state.update(current)
            write_json(paths()[1], current)
        if self.available:
            log("Internet connection restored")
        else:
            log("Internet connection unavailable; five-minute grace period started")
        return self.available


def network_grace_elapsed(state: dict[str, Any]) -> bool:
    unavailable_since = parse_time(state.get("network_unavailable_since"))
    return bool(
        unavailable_since
        and (utc_now() - unavailable_since).total_seconds() >= NETWORK_GRACE_SECONDS
    )


def process_group_id(pane_id: str) -> int:
    payload = run_json(herdr_command("pane", "process-info", "--pane", pane_id))
    value = payload.get("result", {}).get("process_info", {}).get("foreground_process_group_id")
    if not isinstance(value, int):
        raise RuntimeError(f"Herdr did not provide a foreground process group for {pane_id}.")
    return value


def session_id(agent: dict[str, Any]) -> str | None:
    value = agent.get("agent_session", {}).get("value")
    return value if isinstance(value, str) else None


def snapshot_target(agent: dict[str, Any]) -> dict[str, Any]:
    pane_id = agent["pane_id"]
    return {
        "pane_id": pane_id,
        "terminal_id": agent["terminal_id"],
        "agent": agent["agent"],
        "agent_session_id": session_id(agent),
        "process_group_id": process_group_id(pane_id),
        "cwd": agent.get("cwd"),
    }


def load_work_guard_config() -> list[dict[str, Any]]:
    path = state_dir() / "work-guards.json"
    if not path.exists():
        return []
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        guards = config["guards"]
        if config.get("schema_version") != 1 or not isinstance(guards, list):
            raise ValueError("unsupported work guard configuration")
        ids: set[str] = set()
        for guard in guards:
            identifier = guard["id"]
            command = guard["command"]
            if not isinstance(identifier, str) or not identifier or identifier in ids:
                raise ValueError("work guards need unique nonempty ids")
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) and arg for arg in command):
                raise ValueError("work guard command must be an argument list")
            ids.add(identifier)
        return guards
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"Work guard configuration could not be read: {error}") from error


def evaluate_work_guards(state: dict[str, Any]) -> tuple[str, list[str]]:
    statuses = []
    active = False
    for guard in state.get("work_guards", []):
        try:
            output = subprocess.run(guard["command"], capture_output=True, text=True,
                                    check=False, timeout=5, stdin=subprocess.DEVNULL)
            if output.returncode != 0 or len(output.stdout) > 65536:
                raise ValueError("guard failed or returned too much output")
            payload = json.loads(output.stdout)
            status = payload.get("status")
            if payload.get("schema_version") != 1 or status not in {"ready", "active", "unknown"}:
                raise ValueError("invalid guard response")
            statuses.append(f"work_guard:{guard['id']}={status} ({str(payload.get('detail', ''))[:300]})")
            if status == "unknown":
                return "refuse", statuses
            active |= status == "active"
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"Work guard {guard['id']} unavailable: {error}") from error
    return ("active" if active else "terminal"), statuses


def work_guards_ready(state: dict[str, Any]) -> bool:
    try:
        return evaluate_work_guards(state)[0] == "terminal"
    except RuntimeError:
        return False


def arm(dry_run: bool, poll_seconds: int, quiet_seconds: int, warning_seconds: int) -> int:
    boot_id = wait_for_runtime_boot_id()
    reset_stale_run_after_restart(current_boot_id=boot_id)
    root, state_path, warning_path, _ = paths()
    root.mkdir(parents=True, exist_ok=True)
    with completion_lock():
        existing = load_json(state_path)
        if existing and not existing.get("outcome"):
            raise RuntimeError("A night watch is already armed. Use the Windows cancel shortcut first.")
        if warning_path.exists():
            warning = load_json(warning_path) or {}
            cancelable_until = parse_time(warning.get("cancelable_until"))
            if cancelable_until and utc_now() < cancelable_until:
                raise RuntimeError("A Herdr shutdown warning is already active. Cancel it before arming a new run.")
            warning_path.unlink()

        verify_herdr()
        agents = list_agents()
        working = [agent for agent in agents if agent.get("agent_status") == "working"]
        bg_working = count_headless_background_agents(_working_pane_ids(agents))
        total_working = len(working) + bg_working

        state = {
            "schema_version": STATE_SCHEMA_VERSION,
            "demo": False,
            "run_id": str(uuid.uuid4()),
            "boot_id": boot_id,
            "armed_at": iso_now(),
            "dry_run": dry_run,
            "poll_seconds": poll_seconds,
            "quiet_seconds": quiet_seconds,
            "warning_seconds": warning_seconds,
            "all_terminal_since": None,
            "monitoring_scope": LIVE_MONITORING_SCOPE,
            "armed_working_count": total_working,
            "completion_action": preferred_completion_action(),
            "network_unavailable_since": None,
            "targets": [],
            # Freeze the configured safety sources for the entire run.
            "work_guards": load_work_guard_config(),
        }
        write_json(state_path, state)
    log(
        f"ARMED run={state['run_id']} scope={LIVE_MONITORING_SCOPE} "
        f"working_at_arm={total_working} completion_action={state['completion_action']} "
        f"warning_seconds={state['warning_seconds']} dry_run={dry_run}"
    )
    return 0


def demo() -> int:
    """Run the complete visible state sequence without reading Herdr or shutting down Windows."""
    boot_id = wait_for_runtime_boot_id()
    reset_stale_run_after_restart(current_boot_id=boot_id)
    root, state_path, warning_path, _ = paths()
    root.mkdir(parents=True, exist_ok=True)
    with completion_lock():
        existing = load_json(state_path)
        if existing and not existing.get("outcome"):
            raise RuntimeError("A night watch is already armed. Stop it before starting the demo.")
        if warning_path.exists():
            warning_path.unlink()
        state = {
            "schema_version": STATE_SCHEMA_VERSION,
            "demo": True,
            "run_id": str(uuid.uuid4()),
            "boot_id": boot_id,
            "armed_at": iso_now(),
            "dry_run": True,
            "poll_seconds": 1,
            "quiet_seconds": 8,
            "warning_seconds": 15,
            "all_terminal_since": None,
            "monitoring_scope": "demo",
            "completion_action": "shutdown",
            "targets": [],
        }
        write_json(state_path, state)
    log(f"DEMO ARMED run={state['run_id']} - no Windows shutdown will occur")
    return 0


def _resolve_uncertain_status(pane_id: str | None, status: Any) -> str | None:
    """Give Herdr a brief, bounded chance to report a stable status again.

    A pane can report "unknown" (or omit agent_status entirely) for a single
    poll cycle during a short-lived terminal/session transition, such as
    closing or reattaching a pane. That one uncertain reading must not
    permanently discard an otherwise healthy night run. "blocked" is an
    explicit signal rather than an uncertain one, so callers never route it
    through this recheck; it keeps refusing immediately.

    Returns the resolved status string, or None when the pane is still
    uncertain after the recheck window, meaning the caller must refuse.
    """
    if isinstance(status, str) and status not in UNCERTAIN_STATUSES:
        return status
    if not pane_id:
        return None
    for _ in range(UNCERTAIN_STATUS_RECHECK_ATTEMPTS):
        time.sleep(UNCERTAIN_STATUS_RECHECK_INTERVAL_SECONDS)
        try:
            agents = list_agents()
        except RuntimeError:
            continue
        for agent in agents:
            if agent.get("pane_id") == pane_id:
                recheck_status = agent.get("agent_status")
                if isinstance(recheck_status, str) and recheck_status not in UNCERTAIN_STATUSES:
                    return recheck_status
                break
    return None


def target_status(target: dict[str, Any], agents_by_pane: dict[str, dict[str, Any]]) -> tuple[str | None, str | None]:
    agent = agents_by_pane.get(target["pane_id"])
    if not agent:
        return None, "selected pane is no longer an Herdr agent"
    if agent.get("terminal_id") != target["terminal_id"] or agent.get("agent") != target["agent"]:
        return None, "selected pane now hosts a different terminal or agent"
    expected_session = target.get("agent_session_id")
    if expected_session and session_id(agent) != expected_session:
        return None, "selected pane now hosts a different agent session"
    if process_group_id(target["pane_id"]) != target["process_group_id"]:
        return None, "selected pane process changed"
    status = _resolve_uncertain_status(target["pane_id"], agent.get("agent_status"))
    if status is None:
        return None, "Herdr reported an uncertain agent status that did not resolve after a brief recheck"
    return status, None


def evaluate_live_agents() -> tuple[str, list[str]]:
    agents = list_agents()
    statuses: list[str] = []
    for index, agent in enumerate(agents, start=1):
        pane_id = agent.get("pane_id")
        label = pane_id if isinstance(pane_id, str) and pane_id else f"agent-{index}"
        raw_status = agent.get("agent_status")
        status = _resolve_uncertain_status(pane_id, raw_status)
        if status is None:
            reason = "missing-status" if not isinstance(raw_status, str) else "unknown"
            return "refuse", [f"{label}={reason}-after-recheck"]
        statuses.append(f"{label}={status}")
        if status in REFUSAL_STATUSES:
            return "refuse", statuses
        if status not in TERMINAL_STATUSES:
            return "active", statuses
    bg_working = count_headless_background_agents(_working_pane_ids(agents), strict=True)
    if bg_working is None:
        statuses.append("headless_bg=proc-unreadable")
        return "refuse", statuses
    if bg_working > 0:
        statuses.append(f"headless_bg={bg_working}")
        return "active", statuses
    return "terminal", statuses or ["live_agents=0"]


def evaluate_snapshot(state: dict[str, Any]) -> tuple[str, list[str]]:
    agents_by_pane = {agent.get("pane_id"): agent for agent in list_agents()}
    statuses: list[str] = []
    for target in state["targets"]:
        status, reason = target_status(target, agents_by_pane)
        if reason:
            return "refuse", [f"{target['pane_id']}: {reason}"]
        statuses.append(f"{target['pane_id']}={status}")
        if status in REFUSAL_STATUSES:
            return "refuse", statuses
        if status not in TERMINAL_STATUSES:
            return "active", statuses
    return "terminal", statuses


def evaluate(state: dict[str, Any]) -> tuple[str, list[str]]:
    if state.get("demo"):
        return "terminal", ["demo=all_agents_finished"]
    guard_result, guard_statuses = evaluate_work_guards(state)
    if guard_result != "terminal":
        return guard_result, guard_statuses
    verify_herdr()
    if state.get("monitoring_scope") == LIVE_MONITORING_SCOPE:
        result, statuses = evaluate_live_agents()
    else:
        result, statuses = evaluate_snapshot(state)
    return result, statuses + guard_statuses


def schedule_shutdown(state: dict[str, Any], reason: str = "agents_finished") -> str:
    _, _, warning_path, _ = paths()
    warning_seconds = state["warning_seconds"]
    cancelable_until = utc_now() + timedelta(seconds=warning_seconds)
    warning = {
        "run_id": state["run_id"],
        "warning_id": str(uuid.uuid4()),
        "scheduled_at": iso_now(),
        "cancelable_until": cancelable_until.isoformat(),
        "completion_action": completion_action(state.get("completion_action")),
        "reason": reason,
    }
    write_json(warning_path, warning)
    if state["dry_run"]:
        log(
            "DRY RUN: would schedule Windows "
            f"{warning['completion_action']} in {warning_seconds} seconds"
        )
        return warning["warning_id"]
    if warning["completion_action"] == "sleep":
        log(f"Windows sleep will be requested in {warning_seconds} seconds reason={reason}")
        return warning["warning_id"]
    if not powershell_executable():
        warning_path.unlink(missing_ok=True)
        raise RuntimeError("powershell.exe is unavailable; refusing shutdown.")
    # Keep the warning entirely inside the watcher. Starting an equally long
    # Windows countdown here races the final history write: Windows reaches
    # its deadline first and can terminate WSL before the CSV is durable.
    # The final branch records the request and only then asks Windows to shut
    # down immediately.
    log(f"Windows shutdown will be requested in {warning_seconds} seconds reason={reason}")

    return warning["warning_id"]


def request_windows_sleep() -> None:
    powershell = powershell_executable()
    if not powershell:
        raise RuntimeError("powershell.exe is unavailable; refusing sleep mode.")
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; "
        "public static class HerdrPower { [DllImport(\"powrprof.dll\", SetLastError=true)] "
        "public static extern bool SetSuspendState(bool hibernate, bool force, bool disableWakeEvent); }'; "
        "if (-not [HerdrPower]::SetSuspendState($false, $false, $false)) { "
        "throw 'Windows could not enter sleep mode.' }"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Windows could not enter sleep mode: {detail}")
    log("Windows sleep requested")


def request_windows_shutdown_now() -> None:
    powershell = powershell_executable()
    if not powershell:
        raise RuntimeError("powershell.exe is unavailable; refusing immediate shutdown.")
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "& shutdown.exe /s /f /t 0 /d p:4:1 "
        "/c 'Herdr night watch: completion confirmed.'; "
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }"
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Windows could not shut down immediately: {detail}")
    log("Windows shutdown requested immediately after user confirmation")


def abort_shutdown_if_ours(expected_run_id: str | None = None) -> bool | None:
    """Remove our watcher-owned warning without touching other shutdowns."""
    _, _, warning_path, _ = paths()
    try:
        warning = load_json(warning_path)
    except (OSError, UnicodeError, ValueError) as error:
        log(f"Watcher shutdown warning could not be read: {error}")
        return False
    if not warning:
        return None
    if expected_run_id and warning.get("run_id") != expected_run_id:
        log("Watcher shutdown warning belongs to a different run; leaving it untouched")
        return None
    try:
        warning_path.unlink(missing_ok=True)
    except OSError as error:
        log(f"Watcher shutdown warning could not be removed: {error}")
        return False
    log(
        "Windows sleep warning aborted"
        if completion_action(warning.get("completion_action")) == "sleep"
        else "Watcher shutdown warning aborted"
    )
    return True


def warning_was_withdrawn(
    state: dict[str, Any],
    warning_identifier: str | None,
) -> bool:
    """Whether the given warning was withdrawn by a confirmation recheck."""
    return bool(
        warning_identifier
        and isinstance(state, dict)
        and state.get("withdrawn_warning_id") == warning_identifier
    )


def abort_shutdown_or_fail(
    state: dict[str, Any],
    detail: str,
    *,
    require_warning: bool = False,
    warning_identifier: str | None = None,
) -> bool:
    """Abort the active warning or finish the run if cancellation is unsafe.

    A warning that a confirmation recheck withdrew in the meantime does not
    count as a failed abort: the run state is reloaded under the completion
    lock, the caller's dict is synced to the fresh state, and monitoring
    continues instead of failing the run.
    """
    result = abort_shutdown_if_ours(state.get("run_id"))
    if result is True or (result is None and not require_warning):
        return True
    if warning_identifier is not None:
        with completion_lock():
            current = active_run(state.get("run_id"))
            if warning_was_withdrawn(current, warning_identifier):
                state.clear()
                state.update(current)
                log("Confirmation safety check withdrew the warning; monitoring continues")
                return True
    finish(state, "shutdown_abort_failed", detail)
    return False


def withdraw_rechecked_warning(state: dict[str, Any], warning: dict[str, Any]) -> None:
    if abort_shutdown_or_fail(state, "Completion recheck withdrew the warning", require_warning=True):
        state["all_terminal_since"] = None
        state["withdrawn_warning_id"] = warning.get("warning_id")
        write_json(paths()[1], state)


def confirm_completion(expected_warning_id: str | None = None) -> int:
    boot_marker_deadline = confirmation_boot_marker_deadline_seconds()
    if boot_marker_deadline <= 0:
        raise RuntimeError("The Herdr completion warning is no longer active.")
    boot_id = wait_for_runtime_boot_id(boot_marker_deadline)
    reset_stale_run_after_restart(force=True, current_boot_id=boot_id)
    _, _, warning_path, _ = paths()
    with completion_lock():
        state = load_json(paths()[1])
        warning = load_json(warning_path)
        if not state or state.get("outcome"):
            raise RuntimeError("No active night watch is available for confirmation.")
        if not warning or warning.get("run_id") != state.get("run_id"):
            raise RuntimeError("No matching Herdr completion warning is active.")
        if expected_warning_id is not None and warning.get("warning_id") != expected_warning_id:
            raise RuntimeError("The displayed completion warning has been replaced.")
        cancelable_until = parse_time(warning.get("cancelable_until"))
        if not cancelable_until or utc_now() >= cancelable_until:
            raise RuntimeError("The Herdr completion warning is no longer active.")
        if not state.get("demo"):
            try:
                if warning.get("reason") == "network_unavailable":
                    ready = work_guards_ready(state) and not internet_available()
                    statuses = ["network completion readiness rechecked"]
                else:
                    result, statuses = evaluate(state)
                    ready = result == "terminal"
            except RuntimeError:
                withdraw_rechecked_warning(state, warning)
                raise
            if not ready:
                withdraw_rechecked_warning(state, warning)
                raise RuntimeError("Completion refused: work is active or uncertain. " + ", ".join(statuses))
            if utc_now() >= cancelable_until:
                raise RuntimeError("The Herdr completion warning expired during its safety check.")
        if state.get("dry_run"):
            warning_path.unlink(missing_ok=True)
            finish(state, "dry_run_confirmed", "observation confirmation - no Windows action")
            log("DRY RUN: confirmation accepted without a Windows action")
            return 0
        action = completion_action(warning.get("completion_action"))
        outcome = "sleep_confirmed" if action == "sleep" else "shutdown_confirmed"
        if abort_shutdown_if_ours(state.get("run_id")) is not True:
            finish(
                state,
                "shutdown_abort_failed",
                "The active completion warning could not be removed before confirmation.",
            )
            raise ShutdownAbortError(
                "The active completion warning could not be removed before confirmation."
            )
        try:
            # The power action may suspend or terminate Windows immediately.
            # Write the durable request record before invoking that action.
            record_completion(action, "confirmed", state["run_id"])
        except RuntimeError as error:
            finish(state, f"{action}_failed", str(error))
            raise
        if action == "shutdown":
            # Persist the terminal state before an immediate shutdown can
            # terminate WSL. A failed Windows request overwrites it below.
            finish(state, outcome, "completion confirmed by the user")
        try:
            if action == "sleep":
                request_windows_sleep()
            else:
                request_windows_shutdown_now()
        except RuntimeError as error:
            finish(state, f"{action}_failed", str(error))
            raise
        if action == "sleep":
            finish(state, outcome, "completion confirmed by the user")
    return 0


def finish(state: dict[str, Any], outcome: str, detail: str) -> None:
    _, state_path, _, _ = paths()
    state["outcome"] = outcome
    state["finished_at"] = iso_now()
    state["detail"] = detail
    write_json(state_path, state)
    log(f"FINISHED outcome={outcome} detail={detail}")


def watch() -> int:
    boot_id = wait_for_runtime_boot_id()
    reset_stale_run_after_restart(current_boot_id=boot_id)
    _, state_path, _, lock_path = paths()
    state = load_json(state_path)
    if not state:
        raise RuntimeError("No armed night watch found. Start it from the Windows shortcut.")
    if state.get("outcome"):
        log(f"Run already finished with outcome={state['outcome']}")
        return 0

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lock:
        lock_deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= lock_deadline:
                    raise RuntimeError("Another night-watch process is still running after 15 seconds.")
                log("Another night-watch process is stopping; waiting for its lock")
                time.sleep(0.25)
        log(f"WATCHING run={state['run_id']}")
        last_report = ""
        connectivity = ConnectivityMonitor()
        while True:
            current = load_json(state_path)
            if not current or current.get("run_id") != state["run_id"]:
                log("Watch cancelled or replaced")
                return 0
            state = current
            if state.get("outcome"):
                log(f"Run finished elsewhere with outcome={state['outcome']}")
                return 0
            connectivity.refresh(state)
            network_outage_trigger = network_grace_elapsed(state)
            try:
                result, statuses = evaluate(state)
            except RuntimeError as error:
                state["all_terminal_since"] = None
                write_json(state_path, state)
                log(f"Herdr check failed; retrying without shutdown: {error}")
                time.sleep(state["poll_seconds"])
                continue

            report = ", ".join(statuses)
            if report != last_report:
                log(f"STATUS {report}")
                last_report = report
            if result == "refuse":
                finish(state, "refused", report)
                return 0
            if network_outage_trigger and not work_guards_ready(state):
                state["all_terminal_since"] = None
                write_json(state_path, state)
                time.sleep(state["poll_seconds"])
                continue
            if result == "active" and not network_outage_trigger:
                if state.get("all_terminal_since"):
                    state["all_terminal_since"] = None
                    write_json(state_path, state)
                    log("Quiet period reset because Herdr reports active work again")
                time.sleep(state["poll_seconds"])
                continue

            if result == "active":
                warning_reason = "network_unavailable"
                log("Internet has been unavailable for five minutes; starting completion warning")
            else:
                terminal_since = parse_time(state.get("all_terminal_since"))
                if not terminal_since:
                    state["all_terminal_since"] = iso_now()
                    write_json(state_path, state)
                    log(
                        "No Herdr agents are working; "
                        f"quiet period started ({state['quiet_seconds']} seconds)"
                    )
                    time.sleep(state["poll_seconds"])
                    continue
                if (utc_now() - terminal_since).total_seconds() < state["quiet_seconds"]:
                    time.sleep(state["poll_seconds"])
                    continue

                # Recheck immediately before scheduling, then keep watching during the warning.
                try:
                    result, statuses = evaluate(state)
                except RuntimeError as error:
                    state["all_terminal_since"] = None
                    write_json(state_path, state)
                    log(f"Herdr check failed; retrying without shutdown: {error}")
                    time.sleep(state["poll_seconds"])
                    continue
                if result == "refuse":
                    finish(state, "refused", ", ".join(statuses))
                    return 0
                if result != "terminal":
                    log("Final check did not confirm inactivity; continuing without shutdown")
                    state["all_terminal_since"] = None
                    write_json(state_path, state)
                    time.sleep(state["poll_seconds"])
                    continue
                warning_reason = "agents_finished"

            with completion_lock():
                state = active_run(state["run_id"])
                if not state:
                    log("Run cancelled before completion warning could be scheduled")
                    return 0
                try:
                    warning_identifier = schedule_shutdown(state, warning_reason)
                except RuntimeError as error:
                    finish(state, "schedule_failed", str(error))
                    return 1
            deadline = utc_now() + timedelta(seconds=state["warning_seconds"])
            warning_interrupted = False
            while utc_now() < deadline:
                time.sleep(min(5, max(1, state["poll_seconds"])))
                current = active_run(state["run_id"])
                if warning_identifier and current and current.get("withdrawn_warning_id") == warning_identifier:
                    state = current
                    log("Confirmation safety check withdrew the warning; monitoring continues")
                    warning_interrupted = True
                    break
                if not active_run(state["run_id"]):
                    with completion_lock():
                        if active_run(state["run_id"]):
                            continue
                        abort_shutdown_if_ours(state.get("run_id"))
                    log("Completion warning cancelled outside the watcher")
                    return 0
                if warning_reason == "network_unavailable":
                    if connectivity.refresh(state) or not work_guards_ready(state):
                        if not abort_shutdown_or_fail(
                            state,
                            "Internet connectivity returned but the Windows shutdown warning could not be cancelled",
                            require_warning=True,
                            warning_identifier=warning_identifier,
                        ):
                            return 1
                        state["all_terminal_since"] = None
                        write_json(state_path, state)
                        log("Completion warning cancelled because connectivity returned or pending work prevents completion")
                        warning_interrupted = True
                        break
                    continue
                try:
                    result, statuses = evaluate(state)
                except RuntimeError as error:
                    if not abort_shutdown_or_fail(
                        state,
                        f"Herdr check failed and the Windows shutdown warning could not be cancelled: {error}",
                        require_warning=True,
                        warning_identifier=warning_identifier,
                    ):
                        return 1
                    state["all_terminal_since"] = None
                    write_json(state_path, state)
                    log(f"Completion warning cancelled because Herdr check failed: {error}")
                    warning_interrupted = True
                    break
                if result == "refuse":
                    if not abort_shutdown_or_fail(
                        state,
                        "Herdr refused completion and the Windows shutdown warning could not be cancelled",
                        require_warning=True,
                        warning_identifier=warning_identifier,
                    ):
                        return 1
                    if warning_was_withdrawn(state, warning_identifier):
                        state["all_terminal_since"] = None
                        write_json(state_path, state)
                        warning_interrupted = True
                        break
                    finish(state, "refused", ", ".join(statuses))
                    return 0
                if result == "active":
                    if not abort_shutdown_or_fail(
                        state,
                        "Herdr reported active work and the Windows shutdown warning could not be cancelled",
                        require_warning=True,
                        warning_identifier=warning_identifier,
                    ):
                        return 1
                    state["all_terminal_since"] = None
                    write_json(state_path, state)
                    log("Shutdown warning cancelled because Herdr reports active work again")
                    warning_interrupted = True
                    break
            if warning_interrupted:
                continue
            with completion_lock():
                run_id = state["run_id"]
                state = active_run(run_id)
                if not state:
                    abort_shutdown_if_ours(run_id)
                    log("Completion action cancelled before execution")
                    return 0
                warning = load_json(paths()[2])
                if not warning or warning.get("run_id") != state["run_id"]:
                    if warning_was_withdrawn(state, warning_identifier):
                        log("Confirmation safety check withdrew the warning before execution; monitoring continues")
                        continue
                    log("Completion action skipped because its warning is no longer active")
                    return 0
                if warning_reason == "network_unavailable":
                    if connectivity.refresh(state) or not work_guards_ready(state):
                        if not abort_shutdown_or_fail(
                            state,
                            "Internet connectivity returned but the Windows shutdown warning could not be cancelled",
                            require_warning=True,
                            warning_identifier=warning_identifier,
                        ):
                            return 1
                        state["all_terminal_since"] = None
                        write_json(state_path, state)
                        log("Completion warning cancelled because connectivity returned or pending work prevents completion")
                        continue
                else:
                    try:
                        result, statuses = evaluate(state)
                    except RuntimeError as error:
                        if not abort_shutdown_or_fail(
                            state,
                            f"Final Herdr check failed and the Windows shutdown warning could not be cancelled: {error}",
                            require_warning=True,
                            warning_identifier=warning_identifier,
                        ):
                            return 1
                        state["all_terminal_since"] = None
                        write_json(state_path, state)
                        log(f"Completion warning cancelled because the final Herdr check failed: {error}")
                        continue
                    if result == "refuse":
                        if not abort_shutdown_or_fail(
                            state,
                            "Herdr refused completion and the Windows shutdown warning could not be cancelled",
                            require_warning=True,
                            warning_identifier=warning_identifier,
                        ):
                            return 1
                        if warning_was_withdrawn(state, warning_identifier):
                            state["all_terminal_since"] = None
                            write_json(state_path, state)
                            log("Confirmation safety check withdrew the warning before refusing; monitoring continues")
                            continue
                        finish(state, "refused", ", ".join(statuses))
                        return 0
                    if result != "terminal":
                        if not abort_shutdown_or_fail(
                            state,
                            "Herdr reported active work and the Windows shutdown warning could not be cancelled",
                            require_warning=True,
                            warning_identifier=warning_identifier,
                        ):
                            return 1
                        state["all_terminal_since"] = None
                        write_json(state_path, state)
                        log("Completion warning cancelled because Herdr reports active work again")
                        continue
                action = completion_action(state.get("completion_action"))
                completion_detail = (
                    "internet was unavailable for five minutes through the warning"
                    if warning_reason == "network_unavailable"
                    else "no Herdr agents remained working through the warning"
                )
                if not abort_shutdown_or_fail(
                    state,
                    "The active completion warning could not be removed before completion",
                    require_warning=True,
                    warning_identifier=warning_identifier,
                ):
                    return 1
                if warning_was_withdrawn(state, warning_identifier):
                    log("Confirmation safety check withdrew the warning before the completion action; monitoring continues")
                    continue
                if action == "sleep" and not state.get("demo") and not state.get("dry_run"):
                    try:
                        # Sleep can suspend the process before any following
                        # Python statement runs, so record it first.
                        record_completion(action, warning_reason, state["run_id"])
                        request_windows_sleep()
                    except RuntimeError as error:
                        finish(state, "sleep_failed", str(error))
                        raise
                    finish(state, "sleep_requested", completion_detail)
                    return 0
                outcome = "demo_complete" if state.get("demo") else "shutdown_scheduled"
                detail = (
                    "demo completed without a Windows shutdown"
                    if state.get("demo")
                    else completion_detail
                )
                if action == "shutdown" and not state.get("demo") and not state.get("dry_run"):
                    try:
                        # Record both the request and terminal state before the
                        # immediate Windows action can terminate WSL.
                        record_completion(action, warning_reason, state["run_id"])
                        finish(state, outcome, detail)
                        request_windows_shutdown_now()
                    except RuntimeError as error:
                        finish(state, "shutdown_failed", str(error))
                        return 1
                    return 0
                finish(state, outcome, detail)
                return 0


def cancel(source: str, expected_warning_id: str | None = None) -> int:
    reset_stale_run_after_restart(
        force=True,
        boot_marker_deadline=time.monotonic() + CANCEL_BOOT_MARKER_DEADLINE_SECONDS,
    )
    _, state_path, _, _ = paths()
    with completion_lock():
        state = load_json(state_path)
        if expected_warning_id is not None and current_warning_id() != expected_warning_id:
            raise RuntimeError("The displayed completion warning is no longer active.")
        if state and not state.get("outcome"):
            run_id = str(state.get("run_id"))
            finish(state, "cancelled", f"cancelled by {source}")
            abort_shutdown_if_ours(run_id)
            try:
                record_cancellation(source, run_id)
            except (OSError, UnicodeError, csv.Error) as error:
                log(f"CANCELLATION HISTORY ERROR {error}")
            log(f"CANCELLED run={run_id} source={source}")
        elif not state:
            log("No armed night watch found")
            abort_shutdown_if_ours()
        else:
            log(f"Latest run already finished with outcome={state.get('outcome')}")
    return 0


def current_warning_id() -> str | None:
    state = load_json(paths()[1])
    warning = load_json(paths()[2])
    if not state or state.get("outcome") or not warning or warning.get("run_id") != state.get("run_id"):
        return None
    until = parse_time(warning.get("cancelable_until"))
    if not until or utc_now() >= until:
        return None
    return warning.get("warning_id")


def status_payload() -> dict[str, Any]:
    reset_stale_run_after_restart(
        boot_marker_deadline=time.monotonic() + STATUS_BOOT_MARKER_DEADLINE_SECONDS
    )
    _, state_path, warning_path, _ = paths()
    state = load_json(state_path)
    warning = load_json(warning_path)
    if warning:
        cancelable_until = parse_time(warning.get("cancelable_until"))
        if cancelable_until:
            warning["seconds_remaining"] = max(
                0, int((cancelable_until - utc_now()).total_seconds())
            )
    return {
        "state": state,
        "shutdown_warning": warning,
        "preferred_completion_action": preferred_completion_action(),
        "preferred_warning_seconds": preferred_warning_seconds(),
        "live_agents": live_agent_summary(),
    }


def status() -> int:
    print(json.dumps(status_payload(), indent=2, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Fail-closed Herdr night watcher")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--arm", action="store_true", help="Watch all currently reported Herdr agents")
    mode.add_argument("--demo", action="store_true", help="Safely simulate completion, quiet period, and shutdown warning")
    mode.add_argument("--watch", action="store_true", help="Watch an already armed run")
    mode.add_argument("--cancel", action="store_true", help="Cancel the armed run and its own pending shutdown")
    mode.add_argument("--confirm", action="store_true", help="Immediately perform the active completion action after user confirmation")
    mode.add_argument("--warning-status", action="store_true", help="Read only the current warning identity")
    mode.add_argument("--status-channel", action="store_true", help="Serve bounded status requests over stdin/stdout")
    mode.add_argument("--status", action="store_true", help="Show the current run state")
    mode.add_argument("--set-completion-action", choices=sorted(COMPLETION_ACTIONS))
    mode.add_argument("--set-warning-seconds", type=int)
    parser.add_argument("--expected-warning-id")
    parser.add_argument("--cancel-source", default="external_or_legacy")
    parser.add_argument("--dry-run", action="store_true", help="Do everything except invoke Windows shutdown")
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    parser.add_argument("--quiet-seconds", type=int, default=DEFAULT_QUIET_SECONDS)
    parser.add_argument("--warning-seconds", type=int)
    arguments = parser.parse_args()
    if arguments.warning_seconds is not None and not (
        MIN_WARNING_SECONDS <= arguments.warning_seconds <= MAX_WARNING_SECONDS
    ):
        parser.error(
            f"warning seconds must be between {MIN_WARNING_SECONDS} and {MAX_WARNING_SECONDS}"
        )
    selected_warning_seconds = arguments.warning_seconds or preferred_warning_seconds()
    if min(arguments.poll_seconds, arguments.quiet_seconds, selected_warning_seconds) < 1:
        parser.error("poll, quiet, and warning seconds must be positive")
    try:
        if arguments.status_channel:
            from status_channel import serve
            return serve(sys.modules[__name__])
        if arguments.arm:
            return arm(arguments.dry_run, arguments.poll_seconds, arguments.quiet_seconds, selected_warning_seconds)
        if arguments.demo:
            return demo()
        if arguments.watch:
            return watch()
        if arguments.set_completion_action:
            return set_completion_action(arguments.set_completion_action)
        if arguments.set_warning_seconds is not None:
            return set_warning_seconds(arguments.set_warning_seconds)
        if arguments.confirm:
            return confirm_completion(arguments.expected_warning_id)
        if arguments.warning_status:
            print(json.dumps({"warning_id": current_warning_id()}))
            return 0
        if arguments.cancel:
            return cancel(arguments.cancel_source, arguments.expected_warning_id)
        return status()
    except RuntimeError as error:
        log(f"ERROR {error}")
        return 1
    except Exception as error:
        log(f"FATAL {type(error).__name__}: {error}")
        record_diagnostic(
            "FATAL unhandled watcher exception",
            error_type=type(error).__name__,
            traceback=traceback.format_exc(),
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
