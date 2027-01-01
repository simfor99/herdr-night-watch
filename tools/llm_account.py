#!/usr/bin/env python3
"""llm-account: provider-agnostische Kontenverwaltung (N >= 1) mit dünnem agy-Adapter.

Kanonischer Aufruf: llm-account <verb> <provider> [slot]

Geheimnisse (OAuth-Token) verlassen diese Datei nie über stdout, Events oder
Snapshots. Alle Schreibvorgänge auf Credentials sind atomar (mkstemp, chmod 0600,
fsync, os.replace). Isolierte Aufrufe von agy laufen ausnahmslos über den
echten Binary-Pfad (AGY_REAL_BIN), niemals über den $PATH-Wrapper.
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import contextlib
import copy
import fcntl
import hashlib
import importlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Iterator

def _load_daemon_policy() -> Any | None:
    """Lädt `llm_account_daemon_policy` lazy neben `llm_account.py`; gibt bei Fehlern fail-closed `None` zurück."""
    if __package__:
        try:
            return importlib.import_module(f"{__package__}.llm_account_daemon_policy")
        except (ImportError, OSError):
            pass
    try:
        tools_dir = str(Path(__file__).resolve().parent)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        return importlib.import_module("llm_account_daemon_policy")
    except (ImportError, OSError):
        return None

ACTIVE = "active"
RETIRED = "retired"
AUTH_OK = "ok"
AUTH_RELOGIN = "relogin_required"
AUTH_UNAVAILABLE = "unavailable"

FLOOR_PCT = 15
FEFO_FIVE_HOUR_MIN_PCT = 10
DRAIN_ZERO_THRESHOLD_PCT = 2
FEFO_RETURN_FIVE_HOUR_MIN_PCT = 20
RESERVE_SWITCH_BUFFER_PCT = 2
RESERVE_RETURN_HYSTERESIS_PCT = 5
AUTO_SWITCH_WALLCLOCK_BUDGET_S = 120.0
AUTO_SWITCH_STALE_CACHE_MAX_AGE_S = 120.0
LOW_QUOTA_LIVE_PROBE_PCT = 15
LOW_WEEKLY_LIVE_PROBE_PCT = 6
LOW_QUOTA_MAX_CACHE_AGE_S = 20.0
EMERGENCY_COOLDOWN_S = 15.0
REACTIVE_QUARANTINE_TTL_S = 1800.0
EMERGENCY_TRIGGER_REASONS = frozenset({
    "weekly_exhausted",
    "five_hour_exhausted",
    "weekly_reserve_floor",
    "five_hour_reserve_floor",
    "reactive_quota_reached",
    "auth_relogin_required",
    "auth_unavailable",
    "active_slot_missing",
})
DEFAULT_MODEL_CATALOG_FILE = "~/.codex/config/model-catalog.json"
DEFAULT_DISPATCH_SETTINGS_FILE = "~/.local/state/mothr/settings.json"
DISPATCH_PROVIDER_LANE_MAP = {
    "agy": "gemini",
    "agy_claude": "claude_gpt",
}
AUTO_SWITCH_BOUNCE_LOCK_FILE = "auto-switch-bounce.lock"
BLOCKED_STALE_FILE = "blocked-stale.json"
BLOCKED_STALE_SCHEMA = "llm-account-blocked-stale-v1"
DRAIN_GRACE_SECONDS = 180.0
DRAIN_MIN_CHILD_AGE_S = 120.0
DRAIN_QUIESCENCE_SAMPLE_S = 2.0
DRAIN_QUIESCENCE_MAX_CPU_DELTA_S = 0.1
DRAIN_SIGTERM_WAIT_S = 5.0
DRAIN_STATUSLINE_SETTLE_S = 3.0
DRAIN_ESCALATE_AFTER_S = 900.0
DRAIN_PROTECTED_PROCESS_NAMES = frozenset({
    "agy",
    "claude",
    "codex",
    "subagent-dispatch",
    "git",
    "dpkg",
    "apt",
    "apt-get",
})
DRAIN_WARN_BETREFF = "Automatischer Kontowechsel in 3 Minuten"
DRAIN_HANDOVER_BETREFF = "Kontowechsel abgeschlossen — Hintergrundprozess(e) gestoppt"
DRAIN_ESCALATION_BETREFF = "Blockierte Alt-Pane beim AGY-Kontowechsel"
# Obergrenze für regulär arbeitende Panes bei switch_epoch: Zombie-Working fällt auf, reguläre Arbeit nicht alle 15 Min. an nr1.
WORKING_SWITCH_ESCALATE_AFTER_S = 3600.0
ROLLEN_JSON_DEFAULT = Path.home() / ".local" / "state" / "herdr" / "rollen.json"
SUPERSEDED_REDIRECT_TTL_S = 7 * 86400
SUPERSEDED_LABEL_PREFIX = "[abgelöst]"
USAGE_TIMEOUT_S = 12
DEFAULT_AGY_BIN = str(Path.home() / ".local" / "bin" / "agy")
DEFAULT_STATE_DIR = "~/.local/state/llm-accounts"
DEFAULT_SWITCH_DELTAS_FILE = "~/.local/state/mothr/agy-account-switch-deltas.jsonl"
DEFAULT_ROLE_CLASSIFICATIONS_FILE = "~/.local/state/mothr/role-classifications.json"
DEFAULT_ROTATION_CONFIG_FILE = "~/projects/mothr/config/session-rotation.json"
DEFAULT_LIVE_HOME = "~"
DEFAULT_PROC_ROOT = "/proc"
DEFAULT_UNIT_DIR = "~/.config/systemd/user"
SLOT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
DAY_S = 86400.0

# Retention-Deckel für AGY-Profil-Logs (profiles/agy/<slot>/.gemini/antigravity-cli/log/) und events.jsonl
AGY_PROFILE_LOG_NAME_RE = re.compile(r"^cli-\d{8}_\d{6}(?:[._-][A-Za-z0-9]+)?\.log$")
AGY_PROFILE_LOG_MAX_FILES = 100
AGY_PROFILE_LOG_MAX_AGE_S = 3 * DAY_S
AGY_PROFILE_LOG_BATCH_LIMIT = 1000
AGY_PROFILE_LOG_PRUNE_COOLDOWN_S = 600.0
AGY_PROFILE_LOG_PRUNE_STAMP_NAME = ".log-prune.stamp"

EVENTS_FILE = "events.jsonl"
EVENTS_LOCK_FILE = "events.lock"
EVENTS_LOCK_TIMEOUT_S = 0.5
EVENTS_LOCK_POLL_S = 0.02
EVENTS_MAX_BYTES = 5 * 1024 * 1024
EVENTS_MAX_LINES = 5000
EVENTS_KEEP_LINES = 2500


class CliError(Exception):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Pfade und Umgebung (zur Laufzeit gelesen, damit Tests sie überschreiben können)
# ---------------------------------------------------------------------------


def state_dir() -> Path:
    return Path(os.environ.get("LLM_ACCOUNTS_DIR") or DEFAULT_STATE_DIR).expanduser()


def switch_deltas_file() -> Path:
    return Path(os.environ.get("MOTHR_AGY_SWITCH_DELTAS_FILE") or DEFAULT_SWITCH_DELTAS_FILE).expanduser()


def live_home() -> Path:
    return Path(os.environ.get("LLM_ACCOUNTS_HOME") or DEFAULT_LIVE_HOME).expanduser()


def proc_root() -> Path:
    return Path(os.environ.get("LLM_ACCOUNTS_PROC") or DEFAULT_PROC_ROOT)


def agy_binary() -> str:
    validate_agy_binary_override()
    return os.environ.get("AGY_REAL_BIN") or DEFAULT_AGY_BIN


def validate_agy_binary_override() -> None:
    """AGY_REAL_BIN muss ein absoluter Pfad sein. Ein nackter Name liefe über $PATH und könnte den Wrapper treffen."""
    value = os.environ.get("AGY_REAL_BIN")
    if value is not None and not os.path.isabs(value):
        raise CliError(f"AGY_REAL_BIN muss ein absoluter Pfad sein, erhalten: {value!r}.", 2)


def utc_iso(epoch: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch if epoch is not None else time.time()))


def iso_to_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Provider-Adapter
# ---------------------------------------------------------------------------


class AgyAdapter:
    """Dünner Adapter: genau zwei 0600-Dateien tauschen das Konto; Onboarding wird für Profile geseedet."""

    name = "agy"
    lanes = ("gemini", "claude_gpt")
    primary_lane = "gemini"
    token_rel = Path(".gemini/antigravity-cli/antigravity-oauth-token")
    scope_rel = Path(".config/antigravity/credential-user-scope")
    onboarding_rel = Path(".gemini/antigravity-cli/cache/onboarding.json")
    log_dir_rel = Path(".gemini/antigravity-cli/log")
    swap_rels = (token_rel, scope_rel)
    profile_rels = (token_rel, scope_rel, onboarding_rel)
    onboarding_seed = {
        "consumerOnboardingComplete": True,
        "enterpriseOnboardingComplete": False,
        "onboardingComplete": True,
    }
    lane_markers = (("Gemini", "gemini"), ("Claude", "claude_gpt"))
    auth_markers = ("login", "sign in", "unauthorized", "authenticat", "anmeld")

    def usage_argv(self) -> list[str]:
        return [agy_binary(), "-p", "/usage"]


ADAPTERS: dict[str, AgyAdapter] = {"agy": AgyAdapter()}


def get_adapter(name: str) -> AgyAdapter:
    adapter = ADAPTERS.get(name)
    if adapter is None:
        raise CliError(f"Unbekannter Provider {name!r} (heute nur: {', '.join(ADAPTERS)}).", 2)
    return adapter


def validate_slot(slot: str) -> str:
    if not SLOT_RE.fullmatch(slot or ""):
        raise CliError(f"Ungültige Slot-ID {slot!r}: erlaubt sind Kleinbuchstaben, Ziffern, '-' und '_'.", 2)
    return slot


def profile_root(adapter: AgyAdapter, slot: str) -> Path:
    return state_dir() / "profiles" / adapter.name / slot


# ---------------------------------------------------------------------------
# Dateisystem: atomare Schreibvorgänge mit Eigentümer-Rechten (0600/0700)
# ---------------------------------------------------------------------------


def ensure_state() -> Path:
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def ensure_owner_only_dir(path: Path) -> Path:
    root = ensure_state()
    cur = root
    for part in path.relative_to(root).parts:
        cur = cur / part
        cur.mkdir(exist_ok=True)
        os.chmod(cur, 0o700)
    return path


def _fsync_dir(directory: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(path: Path, data: bytes, *, mode: int = 0o600, owner_only: bool = False) -> None:
    if owner_only:
        ensure_owner_only_dir(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    _fsync_dir(path.parent)


def copy_files(src_root: Path, dst_root: Path, rels: tuple[Path, ...], *, owner_only: bool = False) -> None:
    payloads: list[tuple[Path, bytes]] = []
    for rel in rels:
        src = src_root / rel
        try:
            payloads.append((rel, src.read_bytes()))
        except OSError as exc:
            raise CliError(f"Quelldatei fehlt oder ist nicht lesbar: {src} ({exc.strerror})", 3) from exc
    for rel, data in payloads:
        atomic_write(dst_root / rel, data, owner_only=owner_only)


def copy_present(src_root: Path, dst_root: Path, rels: tuple[Path, ...], *, owner_only: bool = False) -> None:
    """Kopiert nur die Dateien, die im Quellverzeichnis existieren (z. B. optionaler Scope)."""
    copy_files(src_root, dst_root, tuple(rel for rel in rels if (src_root / rel).exists()), owner_only=owner_only)


def install_profile_to_live(adapter: "AgyAdapter", pdir: Path) -> None:
    """Profil -> Live-Home: Token immer; Scope nur, wenn das Profil einen hat. Sonst entfernen wir den
    evtl. fremden Scope im Live-Home, damit agy ihn beim nächsten Start sauber neu anlegt."""
    copy_files(pdir, live_home(), (adapter.token_rel,))
    if (pdir / adapter.scope_rel).exists():
        copy_files(pdir, live_home(), (adapter.scope_rel,))
    else:
        _unlink_if_present(live_home() / adapter.scope_rel)


def mirror_live_to_profile(adapter: "AgyAdapter", pdir: Path, token_bytes: bytes) -> None:
    """Live-Home -> Profil bei save: Token aus den bereits geprüften Bytes; Scope spiegeln, fehlende Datei entfernen."""
    atomic_write(pdir / adapter.token_rel, token_bytes, owner_only=True)
    if (live_home() / adapter.scope_rel).exists():
        copy_files(live_home(), pdir, (adapter.scope_rel,), owner_only=True)
    else:
        _unlink_if_present(pdir / adapter.scope_rel)


@contextlib.contextmanager
def _events_lock(lock_path: Path, *, timeout_s: float | None = None) -> Iterator[None]:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), 0o600)
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("events.lock ist keine reguläre Datei")
        os.fchmod(fd, 0o600)
        eff_timeout_s = EVENTS_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + max(0.0, eff_timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise
                time.sleep(min(EVENTS_LOCK_POLL_S, remaining))
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _compact_events_jsonl_locked(
    events_path: Path,
    *,
    max_bytes: int | None = None,
    max_lines: int | None = None,
    keep_lines: int | None = None,
) -> bool:
    """Kürzt events.jsonl atomar auf die letzten keep_lines Zeilen, falls über dem Deckel.

    Vorbedingung: _events_lock wird gehalten. Symlinks und Nicht-Regulärdateien werden nie verändert.
    """
    eff_max_bytes = EVENTS_MAX_BYTES if max_bytes is None else max_bytes
    eff_max_lines = EVENTS_MAX_LINES if max_lines is None else max_lines
    eff_keep_lines = EVENTS_KEEP_LINES if keep_lines is None else keep_lines
    fd = -1
    try:
        fd = os.open(events_path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        size = st.st_size
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read()
    except OSError:
        return False
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    lines = raw.splitlines(keepends=True)
    if size <= eff_max_bytes and len(lines) <= eff_max_lines:
        return False

    keep_count = max(0, int(eff_keep_lines))
    kept = lines[-keep_count:] if keep_count > 0 else []
    if kept and not kept[-1].endswith(b"\n"):
        kept[-1] = kept[-1] + b"\n"
    if eff_max_bytes >= 0 and len(kept) > 1:
        total = sum(len(item) for item in kept)
        drop_idx = 0
        while drop_idx < len(kept) - 1 and total > eff_max_bytes:
            total -= len(kept[drop_idx])
            drop_idx += 1
        if drop_idx:
            kept = kept[drop_idx:]
    atomic_write(events_path, b"".join(kept), mode=0o600, owner_only=False)
    return True


def compact_events_jsonl(
    events_path: Path | None = None,
    *,
    max_bytes: int | None = None,
    max_lines: int | None = None,
    keep_lines: int | None = None,
) -> bool:
    """Strikt fail-open Kompaktierung von events.jsonl unter eigenem Kurz-Lock."""
    try:
        target = events_path if events_path is not None else (state_dir() / EVENTS_FILE)
        if target.is_symlink() or not target.exists():
            return False
        lock_path = target.parent / EVENTS_LOCK_FILE
        with _events_lock(lock_path):
            return _compact_events_jsonl_locked(
                target,
                max_bytes=max_bytes,
                max_lines=max_lines,
                keep_lines=keep_lines,
            )
    except Exception:
        return False


def _open_rel_dir_nofollow(base: Path, rel: Path) -> int | None:
    """Öffnet base/rel segmentweise mit O_DIRECTORY | O_NOFOLLOW; None wenn ein Segment fehlt oder Symlink ist."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cur_fd = -1
    try:
        cur_fd = os.open(base, flags)
        for part in rel.parts:
            if part in ("", ".", ".."):
                return None
            next_fd = os.open(part, flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        result = cur_fd
        cur_fd = -1
        return result
    except OSError:
        return None
    finally:
        if cur_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(cur_fd)


def _prune_cooldown_active(stamp: Path, now: float, cooldown_s: float) -> bool:
    try:
        st = os.lstat(stamp)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    elapsed = now - st.st_mtime
    return 0.0 <= elapsed < cooldown_s


def _touch_prune_stamp_safe(stamp: Path, now: float) -> None:
    fd = -1
    try:
        fd = os.open(
            stamp,
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_TRUNC | getattr(os, "O_NONBLOCK", 0),
            0o600,
        )
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        os.fchmod(fd, 0o600)
        os.write(fd, f"{now:.6f}\n".encode("ascii"))
        try:
            os.utime(fd, (now, now))
        except (TypeError, NotImplementedError, OSError):
            os.utime(stamp, (now, now), follow_symlinks=False)
    except OSError:
        return
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _active_cli_log_target_name(profile_dir: Path, log_dir_rel: Path) -> str | None:
    """Liest den Zielnamen von ../cli.log (falls Symlink in log/), ohne Symlinks zu verfolgen."""
    try:
        log_dir = profile_dir / log_dir_rel
        cli_link = log_dir.parent / "cli.log"
        if not cli_link.is_symlink():
            return None
        target = Path(os.readlink(cli_link))
        if target.parts == (log_dir.name, target.name):
            return target.name
        if target.is_absolute() and target.parent == log_dir:
            return target.name
    except OSError:
        return None
    return None


_UNSET: Any = object()


def prune_profile_logs(
    profile_dir: Path,
    *,
    log_dir_rel: Path = AgyAdapter.log_dir_rel,
    max_files: int | None = None,
    max_age_s: float | None = _UNSET,
    batch_limit: int | None = None,
    cooldown_s: float | None = None,
    stamp_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Ringpuffer-Deckel für zeitgestempelte AGY-Profil-Logs (cli-YYYYMMDD_HHMMSS*.log).

    Strikt fail-open: entfernt ausschließlich reguläre Dateien im log/-Unterordner,
    niemals cli.log, OAuth-Tokens, .config, brain/, conversations/, accounts.json oder Symlinks.
    """
    try:
        eff_max_files = AGY_PROFILE_LOG_MAX_FILES if max_files is None else max_files
        eff_max_age_s: float | None = AGY_PROFILE_LOG_MAX_AGE_S if max_age_s is _UNSET else max_age_s
        eff_batch_limit = AGY_PROFILE_LOG_BATCH_LIMIT if batch_limit is None else batch_limit
        eff_cooldown_s = AGY_PROFILE_LOG_PRUNE_COOLDOWN_S if cooldown_s is None else cooldown_s

        current = time.time() if now is None else float(now)
        stamp = stamp_path if stamp_path is not None else (profile_dir / AGY_PROFILE_LOG_PRUNE_STAMP_NAME)
        if eff_cooldown_s > 0 and _prune_cooldown_active(stamp, current, eff_cooldown_s):
            return {
                "checked": False,
                "deleted": 0,
                "remaining_excess": 0,
                "skipped_cooldown": True,
                "unlink_errors": 0,
                "error": None,
            }

        dir_fd = _open_rel_dir_nofollow(profile_dir, log_dir_rel)
        if dir_fd is None:
            return {
                "checked": False,
                "deleted": 0,
                "remaining_excess": 0,
                "skipped_cooldown": False,
                "unlink_errors": 0,
                "error": None,
            }

        try:
            protected: set[str] = set()
            active_target = _active_cli_log_target_name(profile_dir, log_dir_rel)
            if active_target:
                protected.add(active_target)

            entries: list[tuple[int, str]] = []
            with os.scandir(dir_fd) as it:
                for entry in it:
                    name = entry.name
                    if not AGY_PROFILE_LOG_NAME_RE.fullmatch(name):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    entries.append((st.st_mtime_ns, name))

            entries.sort()
            max_keep = max(0, int(eff_max_files))
            cutoff_ns = (
                int((current - eff_max_age_s) * 1_000_000_000)
                if (eff_max_age_s is not None and eff_max_age_s >= 0)
                else None
            )
            keep_from_idx = max(0, len(entries) - max_keep)
            candidates: list[str] = []
            for idx, (mtime_ns, name) in enumerate(entries):
                if name in protected:
                    continue
                if idx < keep_from_idx or (cutoff_ns is not None and mtime_ns < cutoff_ns):
                    candidates.append(name)

            limit = max(0, int(eff_batch_limit))
            to_delete = candidates[:limit]
            deleted = 0
            unlink_errors = 0
            first_error: str | None = None
            for name in to_delete:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                    deleted += 1
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    unlink_errors += 1
                    if first_error is None:
                        first_error = str(exc)
                    continue
        finally:
            with contextlib.suppress(OSError):
                os.close(dir_fd)

        if eff_cooldown_s > 0:
            _touch_prune_stamp_safe(stamp, current)

        return {
            "checked": True,
            "deleted": deleted,
            "remaining_excess": max(0, len(candidates) - deleted),
            "skipped_cooldown": False,
            "unlink_errors": unlink_errors,
            "error": first_error,
        }
    except Exception as exc:
        return {
            "checked": False,
            "deleted": 0,
            "remaining_excess": 0,
            "skipped_cooldown": False,
            "unlink_errors": 0,
            "error": str(exc),
        }


def prune_slot_logs(
    adapter: AgyAdapter,
    slot_id: str,
    *,
    max_files: int | None = None,
    max_age_s: float | None = _UNSET,
    batch_limit: int | None = None,
    cooldown_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    return prune_profile_logs(
        profile_root(adapter, slot_id),
        log_dir_rel=adapter.log_dir_rel,
        max_files=max_files,
        max_age_s=max_age_s,
        batch_limit=batch_limit,
        cooldown_s=cooldown_s,
        now=now,
    )


def _prune_provider_logs_safe(adapter: AgyAdapter, *, now: float | None = None) -> None:
    """Strikt fail-open Retention über alle Profil-Ordner eines Providers und übergroße events.jsonl."""
    try:
        profiles_dir = state_dir() / "profiles" / adapter.name
        if profiles_dir.is_dir() and not profiles_dir.is_symlink():
            with os.scandir(profiles_dir) as it:
                for entry in it:
                    if not SLOT_RE.fullmatch(entry.name):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    prune_slot_logs(adapter, entry.name, now=now)
    except Exception:
        pass
    try:
        events_path = state_dir() / EVENTS_FILE
        st = os.lstat(events_path)
        if stat.S_ISREG(st.st_mode) and st.st_size > EVENTS_MAX_BYTES:
            compact_events_jsonl(events_path)
    except Exception:
        pass


def log_event(event: str, **fields: Any) -> None:
    root = ensure_state()
    record = {"ts": utc_iso(), "event": event}
    record.update({k: v for k, v in fields.items() if v is not None})
    line = json.dumps(record, ensure_ascii=False) + "\n"
    events_path = root / EVENTS_FILE
    lock_path = root / EVENTS_LOCK_FILE
    try:
        with _events_lock(lock_path):
            fd = os.open(events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)
            with contextlib.suppress(Exception):
                _compact_events_jsonl_locked(events_path)
    except OSError:
        fd = os.open(events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line)


@contextlib.contextmanager
def switch_lock() -> Iterator[None]:
    root = ensure_state()
    fd = os.open(root / "switch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Registry (accounts.json, keine Secrets)
# ---------------------------------------------------------------------------


MAX_JSON_FILE_BYTES = 2 * 1024 * 1024


def _read_json_nofollow(path: Path) -> dict[str, Any] | None:
    """Liest JSON strikt über O_NOFOLLOW + O_NONBLOCK + S_ISREG + Größenlimit.

    Verweigert Symlinks, Nicht-Dateien, übergroße Dateien und defektes JSON; O_NONBLOCK verhindert
    Blockade an einer FIFO, die statt einer regulären Datei gelegt wurde (S_ISREG verwirft sie fail-closed).
    """
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON_FILE_BYTES:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = json.load(fh)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    return data if isinstance(data, dict) else None


def _read_quotas_snapshot_safe(path: Path | None = None) -> dict[str, Any] | None:
    return _read_json_nofollow(path or (state_dir() / QUOTA_SNAPSHOT_FILE))


def load_registry() -> dict[str, Any]:
    path = state_dir() / "accounts.json"
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CliError("accounts.json ist keine reguläre Datei.", 3)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = json.load(fh)
    except FileNotFoundError:
        return {"version": 1, "providers": {}}
    except CliError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CliError(f"accounts.json ist nicht lesbar: {exc}", 3) from exc
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if not isinstance(data, dict):
        raise CliError("accounts.json hat unerwartetes Format.", 3)
    data.setdefault("providers", {})
    return data


def save_registry(reg: dict[str, Any]) -> None:
    payload = json.dumps(reg, indent=2, ensure_ascii=False) + "\n"
    atomic_write(state_dir() / "accounts.json", payload.encode("utf-8"), owner_only=True)


def provider_block(reg: dict[str, Any], adapter: AgyAdapter) -> dict[str, Any]:
    return reg["providers"].setdefault(
        adapter.name, {"active_account": None, "switch_epoch": None, "slots": []}
    )


def find_slot(block: dict[str, Any], slot_id: str) -> dict[str, Any] | None:
    return next((s for s in block["slots"] if s.get("id") == slot_id), None)


def slot_for_email(block: dict[str, Any], email: str) -> dict[str, Any] | None:
    return next((s for s in block["slots"] if s.get("email") == email), None)


def mark_active(block: dict[str, Any], slot_id: str) -> None:
    # Sekundengenau abgeschnitten würde ein Prozess, der kurz vor dem Wechsel startete, als neuer gelten.
    if block.get("active_account") != slot_id:
        block["active_account"] = slot_id
        block["switch_epoch"] = time.time()


def identity_from_bytes(raw: bytes) -> str | None:
    """E-Mail aus genau diesen Token-Bytes. Identität und Kopie müssen dieselben Bytes verwenden."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    email = data.get("id_token_email") if isinstance(data, dict) else None
    return email if isinstance(email, str) and email else None


def read_id_email(token_path: Path) -> str | None:
    try:
        raw = token_path.read_bytes()
    except OSError:
        return None
    return identity_from_bytes(raw)


def invalidate_caches() -> list[str]:
    removed: list[str] = []
    quota_cache = live_home() / ".cache/quota-axi/quotas.json"
    if _unlink_if_present(quota_cache):
        removed.append("quota-axi/quotas.json")
    resolver_dir = live_home() / ".local/state/herdr/dispatch-resolve-cache"
    if resolver_dir.is_dir():
        for entry in resolver_dir.iterdir():
            if not entry.is_file() or entry.name == "quota-axi-refresh.state.json" or entry.name.endswith(".lock"):
                continue
            if _unlink_if_present(entry):
                removed.append(f"dispatch-resolve-cache/{entry.name}")
    return removed


def _unlink_if_present(path: Path) -> bool:
    """Entfernt eine Datei; verschwindet sie zwischen Prüfung und Löschen, ist das kein Fehler."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


# ---------------------------------------------------------------------------
# Heal: deterministischer Schutz gegen savingTokenSource-Clobbering
# ---------------------------------------------------------------------------


def heal_locked(adapter: AgyAdapter) -> str:
    """Muss unter switch_lock aufgerufen werden. Liefert den Ausgang als Kurzcode."""
    live_token = live_home() / adapter.token_rel
    if not live_token.exists():
        return "no_live_token"
    reg = load_registry()
    block = provider_block(reg, adapter)
    active_id = block.get("active_account")
    if not active_id:
        return "no_active"
    active = find_slot(block, active_id)
    if active is None:
        raise CliError(f"active_account {active_id!r} fehlt in den Slots der Registry.", 3)
    # Die Live-Datei wird genau einmal gelesen. Identität und Kopie stammen aus denselben Bytes, sonst könnte
    # ein Alt-Prozess zwischen Prüfung und Kopie ein fremdes Token in das Profil dieses Kontos schreiben.
    try:
        with live_token.open("rb") as fh:
            live_mtime = os.fstat(fh.fileno()).st_mtime  # Mtime und Bytes aus demselben Deskriptor
            token_bytes = fh.read()
    except OSError:
        return "unreadable"
    live_email = identity_from_bytes(token_bytes)
    if live_email is None:
        return "unreadable"

    pdir = profile_root(adapter, active_id)
    if live_email == active.get("email"):
        # Token nur bei neuerem Stand syncen; der Scope zählt, sobald er im Live-Home neu oder anders ist.
        profile_token = pdir / adapter.token_rel
        live_scope = live_home() / adapter.scope_rel
        token_newer = not profile_token.exists() or live_mtime > profile_token.stat().st_mtime
        scope_new = live_scope.exists() and (
            not (pdir / adapter.scope_rel).exists() or live_scope.read_bytes() != (pdir / adapter.scope_rel).read_bytes()
        )
        if token_newer:
            atomic_write(pdir / adapter.token_rel, token_bytes, owner_only=True)
        if scope_new:
            copy_files(live_home(), pdir, (adapter.scope_rel,), owner_only=True)
        return "synced" if (token_newer or scope_new) else "current"

    # Clobber: ein Alt-Prozess hat das Token eines anderen Kontos in die Live-Datei geschrieben.
    if not (pdir / adapter.token_rel).exists():
        raise CliError(f"Profil {active_id} hat kein Token; Wiederherstellung nicht möglich.", 3)
    origin = slot_for_email(block, live_email)
    rescued_to: str | None = None
    quarantined = False
    if origin is not None:
        # Nur das Token gehört zum Alt-Prozess. Der Scope im Live-Home gehört weiter zum aktiven Konto und
        # wird deshalb nie in den Ursprungs-Slot kopiert; ein dort fehlender Scope bleibt fehlend.
        origin_dir = profile_root(adapter, origin["id"])
        atomic_write(origin_dir / adapter.token_rel, token_bytes, owner_only=True)
        rescued_to = origin["id"]
    else:
        qdir = ensure_owner_only_dir(state_dir() / "quarantine" / f"{time.time_ns()}")
        atomic_write(qdir / adapter.token_rel, token_bytes, owner_only=True)
        copy_present(live_home(), qdir, tuple(r for r in adapter.swap_rels if r != adapter.token_rel), owner_only=True)
        quarantined = True
    install_profile_to_live(adapter, pdir)
    # Solange das fremde Token live war, haben quota-axi und Resolver das falsche Konto gemessen und gecacht.
    removed = invalidate_caches()
    log_event(
        "clobber_recovered",
        provider=adapter.name,
        active=active_id,
        rescued_to=rescued_to,
        quarantined=quarantined,
        caches_removed=len(removed),
    )
    return "clobber_recovered"


# ---------------------------------------------------------------------------
# Verben
# ---------------------------------------------------------------------------


def cmd_save(adapter: AgyAdapter, slot: str, label: str | None) -> str:
    validate_slot(slot)
    with switch_lock():
        try:
            token_bytes = (live_home() / adapter.token_rel).read_bytes()
        except OSError:
            token_bytes = None
        live_email = identity_from_bytes(token_bytes) if token_bytes is not None else None
        if live_email is None:
            raise CliError("Kein lesbares Live-Token zum Sichern gefunden.", 3)
        reg = load_registry()
        block = provider_block(reg, adapter)
        owner = slot_for_email(block, live_email)
        if owner is not None and owner["id"] != slot:
            raise CliError(f"Diese E-Mail gehört bereits zu Slot {owner['id']}.", 4)
        entry = find_slot(block, slot)
        if entry is not None and entry.get("email") != live_email:
            raise CliError(f"Slot {slot} gehört zu einer anderen E-Mail; bitte einen neuen Slot wählen.", 4)
        mirror_live_to_profile(adapter, profile_root(adapter, slot), token_bytes)
        if entry is None:
            entry = {"id": slot, "label": label or slot, "email": live_email, "state": ACTIVE}
            block["slots"].append(entry)
        else:
            entry["state"] = ACTIVE
            if label:
                entry["label"] = label
        mark_active(block, slot)
        save_registry(reg)
    return f"Slot {slot} ({live_email}) gesichert und als aktiv registriert."


OPENER_SHIM_TEMPLATE = r'''#!__PYTHON__
"""xdg-open-Ersatz für `llm-account login`: öffnet die OAuth-URL im laufenden Axi-Chrome.

Reihenfolge: (a) Zwischenablage, (b) CDP-Tab im laufenden Chrome, (c) Windows-Chrome-Debugprofil,
(d) Standardbrowser über PowerShell. Niemals /usr/bin/google-chrome.
"""
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

CLIP_DEFAULT = "/mnt/c/Windows/System32/clip.exe"
PS_DEFAULT = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
CHROME_EXE = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CMD_EXE = os.environ.get("LLM_ACCOUNTS_CMD_EXE") or "/mnt/c/Windows/System32/cmd.exe"
CDP_TIMEOUT_S = 3
CLIP_TIMEOUT_S = 2
PS_TIMEOUT_S = 15


def windows_local_app_data():
    """%LOCALAPPDATA% of the current Windows user, read through cmd.exe; None if unavailable."""
    try:
        done = subprocess.run(
            [CMD_EXE, "/C", "echo %LOCALAPPDATA%"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            cwd="/mnt/c",
            timeout=CDP_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = done.stdout.strip()
    return value if re.match(r"^[A-Za-z]:\\", value) else None


def chrome_profile_dir():
    """Windows path of the dedicated Chrome debug profile; LLM_ACCOUNT_CHROME_PROFILE overrides it."""
    override = os.environ.get("LLM_ACCOUNT_CHROME_PROFILE")
    if override:
        return override
    local_app_data = windows_local_app_data()
    if not local_app_data:
        return None
    return local_app_data.rstrip("\\") + r"\Google\Chrome-Debug-Profile"


def info(message):
    print(message, file=sys.stderr)


def valid_url(url):
    if "\n" in url or "\r" in url:
        return False
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def clip_copy(url):
    clip = os.environ.get("LLM_ACCOUNTS_CLIP", CLIP_DEFAULT)
    if not clip:
        return False
    if not os.path.exists(clip):
        clip = shutil.which("clip.exe")
    if not clip:
        return False
    try:
        subprocess.run([clip], input=url.encode("utf-8"), timeout=CLIP_TIMEOUT_S, check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def gateway_hosts():
    """Default-Gateway aus /proc/net/route (Little-Endian-Hex), unter WSL der Windows-Host."""
    try:
        with open("/proc/net/route", encoding="utf-8") as fh:
            rows = fh.readlines()[1:]
    except OSError:
        return []
    for row in rows:
        fields = row.split()
        if len(fields) >= 3 and fields[1] == "00000000":
            try:
                raw = bytes.fromhex(fields[2])[::-1]
            except ValueError:
                return []
            return [".".join(str(octet) for octet in raw)]
    return []


def cdp_hosts():
    explicit = os.environ.get("LLM_ACCOUNTS_CDP_HOST")
    if explicit:
        return [explicit]
    hosts = ["127.0.0.1"]
    for host in gateway_hosts():
        if host not in hosts:
            hosts.append(host)
    return hosts


def open_in_cdp(url):
    """Öffnet die URL als neuen Tab. PUT zuerst, GET für ältere Chrome-Versionen. Liefert den Host oder None."""
    port = os.environ.get("LLM_ACCOUNTS_CDP_PORT", "9222")
    target = "/json/new?" + urllib.parse.quote(url, safe="")
    for host in cdp_hosts():
        for method in ("PUT", "GET"):
            request = urllib.request.Request(
                f"http://{host}:{port}{target}", method=method, data=b"" if method == "PUT" else None
            )
            try:
                with urllib.request.urlopen(request, timeout=CDP_TIMEOUT_S) as response:
                    if response.status == 200:
                        return host
            except urllib.error.HTTPError:
                continue
            except (urllib.error.URLError, OSError):
                break
    return None


def powershell():
    found = shutil.which("powershell.exe")
    if found:
        return found
    return PS_DEFAULT if os.path.exists(PS_DEFAULT) else None


def wslenv_with_login_url(existing):
    """WSLENV mit LLM_LOGIN_URL, bestehende Einträge und deren Flags bleiben erhalten.

    Ohne Flag wird die Variable von WSL an den Windows-Prozess weitergereicht; ein Pfad-Flag wäre falsch.
    """
    entries = [entry for entry in (existing or "").split(":") if entry]
    if "LLM_LOGIN_URL" not in {entry.split("/", 1)[0] for entry in entries}:
        entries.append("LLM_LOGIN_URL")
    return ":".join(entries)


def run_powershell(ps, command, url):
    env = dict(os.environ, LLM_LOGIN_URL=url, WSLENV=wslenv_with_login_url(os.environ.get("WSLENV")))
    try:
        done = subprocess.run([ps, "-NoProfile", "-Command", command], env=env, capture_output=True,
                              timeout=PS_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def main(argv):
    if len(argv) < 2:
        info("[llm-account] Keine URL übergeben.")
        return 2
    url = argv[1]
    if not valid_url(url):
        info("[llm-account] Abgelehnt: nur http(s)-URLs werden geöffnet.")
        return 2
    copied = clip_copy(url)
    if open_in_cdp(url):
        if copied:
            info("[llm-account] Login-URL in Axi-Chrome geöffnet & in Zwischenablage kopiert.")
        else:
            info("[llm-account] Login-URL in Axi-Chrome geöffnet (Zwischenablage nicht verfügbar).")
        return 0
    ps = powershell()
    if ps is None:
        info(f"[llm-account] Kein Browser-Start möglich. Login-URL manuell öffnen: {url}")
        return 1
    profile = chrome_profile_dir()
    # Start-Process verkettet das Array ohne Quoting; der Profilpfad braucht deshalb eigene doppelte
    # Anführungszeichen in der nativen Befehlszeile. Einfache Anführungszeichen im PowerShell-Literal verdoppeln.
    profile_ps = (profile or "").replace("'", "''")
    chrome_cmd = (f"Start-Process '{CHROME_EXE}' -ArgumentList "
                  f"@('--user-data-dir=\"{profile_ps}\"', $env:LLM_LOGIN_URL)") if profile else ""
    if profile and run_powershell(ps, chrome_cmd, url):
        info("[llm-account] Axi-Chrome nicht erreichbar; Login-URL im Windows-Chrome-Debugprofil geöffnet.")
        return 0
    if run_powershell(ps, "Start-Process $env:LLM_LOGIN_URL", url):
        info("[llm-account] Login-URL über den Standardbrowser geöffnet.")
        return 0
    info(f"[llm-account] Browser-Start fehlgeschlagen. Login-URL manuell öffnen: {url}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''


def opener_shim_source() -> str:
    return OPENER_SHIM_TEMPLATE.replace("__PYTHON__", sys.executable)


def cmd_login(adapter: AgyAdapter, slot: str, label: str | None) -> str:
    validate_slot(slot)
    stage = ensure_owner_only_dir(state_dir() / "profiles" / adapter.name / f".login-{slot}-{os.getpid()}")
    try:
        atomic_write(stage / adapter.onboarding_rel, json.dumps(adapter.onboarding_seed).encode("utf-8"), owner_only=True)
        # xdg-open-Ersatz nur für diesen interaktiven Lauf; wird mit dem Staging-Verzeichnis gelöscht.
        bin_dir = stage / "bin"
        bin_dir.mkdir(exist_ok=True)
        os.chmod(bin_dir, 0o700)
        shim = bin_dir / "xdg-open"
        atomic_write(shim, opener_shim_source().encode("utf-8"), mode=0o700)
        env = dict(os.environ, HOME=str(stage))
        env["PATH"] = os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")])
        env["BROWSER"] = str(shim)
        # Interaktiver OAuth-Flow: stdin/stdout bleiben am Terminal. Direktpfad, nie $PATH-Wrapper.
        proc = subprocess.run([agy_binary(), "-p", "/usage"], env=env, check=False)
        email = read_id_email(stage / adapter.token_rel)
        if email is None:
            raise CliError(f"Login für {slot} hat kein lesbares Token hinterlassen (agy Exit {proc.returncode}).", 5)
        with switch_lock():
            reg = load_registry()
            block = provider_block(reg, adapter)
            owner = slot_for_email(block, email)
            if owner is not None and owner["id"] != slot:
                raise CliError(f"Diese E-Mail gehört bereits zu Slot {owner['id']}.", 4)
            entry = find_slot(block, slot)
            if entry is not None and entry.get("email") != email:
                raise CliError(f"Slot {slot} gehört zu einer anderen E-Mail; Login verworfen.", 4)
            copy_present(stage, profile_root(adapter, slot), adapter.profile_rels, owner_only=True)
            if entry is None:
                block["slots"].append({"id": slot, "label": label or slot, "email": email, "state": ACTIVE})
            else:
                entry["state"] = ACTIVE
                if label:
                    entry["label"] = label
            save_registry(reg)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return f"Slot {slot} ({email}) angemeldet und registriert. Das aktive Konto blieb unverändert."


def _switch_slot_locked(adapter: AgyAdapter, slot: str) -> dict[str, Any]:
    """Kernlogik für den Kontowechsel. Vorbedingung: switch_lock() wird bereits vom Aufrufer gehalten."""
    reg = load_registry()
    target = find_slot(provider_block(reg, adapter), slot)
    if target is None:
        raise CliError(f"Unbekannter Slot {slot}.", 4)
    if target.get("state") != ACTIVE:
        raise CliError(f"Slot {slot} ist retired und kann nicht aktiviert werden.", 4)
    pdir = profile_root(adapter, slot)
    if not (pdir / adapter.token_rel).exists():
        raise CliError(f"Profil {slot} ist unvollständig; zuerst save oder login ausführen.", 3)
    heal_result = heal_locked(adapter)
    if heal_result == "unreadable":
        raise CliError("Live-Token ist nicht lesbar; Wechsel abgebrochen.", 3)
    reg = load_registry()
    block = provider_block(reg, adapter)
    previous = block.get("active_account")
    # Vor dem Kopieren prüfen: stimmen die Live-Dateien nach heal bereits mit dem Slot überein?
    unchanged = previous == slot and _live_matches_profile(adapter, pdir)
    # Ziel vollständig lesen, bevor die Live-Dateien angefasst werden; alte Live-Dateien für ein Zurücksetzen sichern.
    target_token = _read_or_none(pdir / adapter.token_rel)
    target_scope = _read_or_none(pdir / adapter.scope_rel)
    if target_token is None:
        raise CliError(f"Profil {slot} ist unvollständig; Token nicht lesbar. Wechsel abgebrochen.", 3)
    if (pdir / adapter.scope_rel).exists() and target_scope is None:
        raise CliError(f"Profil {slot} hat einen nicht lesbaren Scope. Wechsel abgebrochen.", 3)
    old_token = _read_or_none(live_home() / adapter.token_rel)
    old_scope = _read_or_none(live_home() / adapter.scope_rel)
    try:
        install_profile_to_live(adapter, pdir)
        block["active_account"] = slot
        if not unchanged:
            if previous and previous != slot:
                block["previous_account"] = previous
                if block.get("switch_epoch") is not None:
                    block["previous_switch_epoch"] = block.get("switch_epoch")
            block["switch_epoch"] = time.time()  # unveränderte Panes dürfen nicht als veraltet gelten
        save_registry(reg)
    except BaseException:
        _restore_live(adapter, old_token, old_scope)
        raise
    removed = invalidate_caches()
    log_event(
        "switch",
        provider=adapter.name,
        from_slot=previous,
        to_slot=slot,
        heal=heal_result,
        caches_removed=len(removed),
    )
    return {
        "previous": previous,
        "slot": slot,
        "heal": heal_result,
        "unchanged": unchanged,
        "switch_epoch": block.get("switch_epoch"),
        "caches_removed": len(removed),
    }


def cmd_use(adapter: AgyAdapter, slot: str) -> str:
    validate_slot(slot)
    with switch_lock():
        info = _switch_slot_locked(adapter, slot)
    return f"Aktives Konto gewechselt: {info['previous'] or '-'} -> {slot}."


def cmd_prefer(adapter: AgyAdapter, slot: str | None) -> str:
    """Setzt das bevorzugte Konto und wechselt sofort darauf; ohne Slot gilt wieder allein die Automatik."""
    if slot is not None:
        validate_slot(slot)
    with switch_lock():
        reg = load_registry()
        block = provider_block(reg, adapter)
        if slot is not None:
            target = find_slot(block, slot)
            if target is None:
                raise CliError(f"Unbekannter Slot {slot}.", 4)
            if target.get("state") != ACTIVE:
                raise CliError(f"Slot {slot} ist nicht aktiv.", 4)
            if block.get("active_account") != slot:
                _switch_slot_locked(adapter, slot)
                reg = load_registry()
                block = provider_block(reg, adapter)
        block["preferred_account"] = slot
        save_registry(reg)
        log_event("prefer", provider=adapter.name, slot=slot)
    if slot is None:
        return "Kein bevorzugtes Konto mehr, die Automatik wählt."
    return f"Bevorzugtes Konto: {slot}. Es bleibt aktiv, solange es Guthaben hat."


def _read_or_none(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _restore_live(adapter: AgyAdapter, old_token: bytes | None, old_scope: bytes | None) -> None:
    """Stellt die vorherigen Live-Dateien wieder her, wenn ein Kontowechsel auf halber Strecke scheitert.

    Ohne owner_only: das Live-Home liegt nicht unter dem State-Verzeichnis, owner_only würde dort abbrechen.
    Fehlte vorher eine Datei, wird die neu geschriebene wieder entfernt.
    """
    if old_token is not None:
        atomic_write(live_home() / adapter.token_rel, old_token)
    else:
        _unlink_if_present(live_home() / adapter.token_rel)
    if old_scope is not None:
        atomic_write(live_home() / adapter.scope_rel, old_scope)
    else:
        _unlink_if_present(live_home() / adapter.scope_rel)


def _live_matches_profile(adapter: AgyAdapter, pdir: Path) -> bool:
    def same(rel: Path) -> bool:
        try:
            return (live_home() / rel).read_bytes() == (pdir / rel).read_bytes()
        except OSError:
            return False

    if not same(adapter.token_rel):
        return False
    if (pdir / adapter.scope_rel).exists():
        return same(adapter.scope_rel)
    return not (live_home() / adapter.scope_rel).exists()


def cmd_retire(adapter: AgyAdapter, slot: str, force: bool) -> str:
    validate_slot(slot)
    with switch_lock():
        reg = load_registry()
        block = provider_block(reg, adapter)
        target = find_slot(block, slot)
        if target is None:
            raise CliError(f"Unbekannter Slot {slot}.", 4)
        if target.get("state") == RETIRED:
            return f"Slot {slot} ist bereits retired."
        active_slots = [s for s in block["slots"] if s.get("state") == ACTIVE]
        if target.get("state") == ACTIVE and len(active_slots) == 1 and not force:
            raise CliError(f"Slot {slot} ist der letzte aktive Slot; --force erforderlich.", 4)
        if block.get("active_account") == slot and not force:
            raise CliError(f"Slot {slot} ist das aktive Konto; --force erforderlich.", 4)
        target["state"] = RETIRED
        save_registry(reg)
        (state_dir() / "quotas.json").unlink(missing_ok=True)
        log_event("retire", provider=adapter.name, slot=slot, forced=force)
    return f"Slot {slot} ist retired."


def cmd_heal(adapter: AgyAdapter) -> str:
    with switch_lock():
        result = heal_locked(adapter)
    _prune_provider_logs_safe(adapter)
    return result


# ---------------------------------------------------------------------------
# Quota-Status
# ---------------------------------------------------------------------------


def parse_usage_tsv(text: str, adapter: AgyAdapter = ADAPTERS["agy"]) -> dict[str, dict[str, Any]]:
    """Zeilen: ModelGroup \\t LimitType \\t Remaining% \\t ResetIso."""
    lanes: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        group, limit, pct_raw, reset_raw = (p.strip() for p in parts[:4])
        lane = next((ln for marker, ln in adapter.lane_markers if marker in group), None)
        if lane is None:
            continue
        match = re.fullmatch(r"(\d{1,3})%?", pct_raw)
        if not match or int(match.group(1)) > 100:
            continue
        pct = int(match.group(1))
        if "Five Hour" not in limit and "Weekly" not in limit:
            continue  # unbekannter Limit-Typ: keine leere, scheinbar gesunde Lane
        entry = lanes.setdefault(lane, {"five_hour_pct": None, "five_hour_reset": None, "weekly_pct": None, "weekly_reset": None})
        if "Five Hour" in limit:
            entry["five_hour_pct"], entry["five_hour_reset"] = pct, reset_raw or None
        elif "Weekly" in limit:
            entry["weekly_pct"], entry["weekly_reset"] = pct, reset_raw or None
    return lanes


def probe_slot(adapter: AgyAdapter, slot_id: str, *, prune_logs: bool = True) -> dict[str, Any]:
    root = profile_root(adapter, slot_id)
    token = root / adapter.token_rel
    if read_id_email(token) is None:
        return {"auth_state": AUTH_RELOGIN, "lanes": {}}
    env = dict(os.environ, HOME=str(root), BROWSER="false", DISPLAY="", XDG_OPEN="")
    try:
        try:
            proc = subprocess.run(
                adapter.usage_argv(),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=USAGE_TIMEOUT_S,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return {"auth_state": AUTH_UNAVAILABLE, "lanes": {}}
        lanes = parse_usage_tsv(proc.stdout, adapter)
        if lanes and proc.returncode == 0:
            return {"auth_state": AUTH_OK, "lanes": lanes}
        haystack = f"{proc.stdout}\n{proc.stderr}".lower()
        if any(marker in haystack for marker in adapter.auth_markers):
            return {"auth_state": AUTH_RELOGIN, "lanes": {}}
        return {"auth_state": AUTH_UNAVAILABLE, "lanes": {}}
    finally:
        if prune_logs:
            prune_slot_logs(adapter, slot_id)


def probe_slots(
    adapter: AgyAdapter,
    slots: list[dict[str, Any]],
    *,
    prune_logs: bool = True,
) -> dict[str, dict[str, Any]]:
    if not slots:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(slots)) as pool:
        if prune_logs:
            futures = {s["id"]: pool.submit(probe_slot, adapter, s["id"]) for s in slots}
        else:
            futures = {s["id"]: pool.submit(probe_slot, adapter, s["id"], prune_logs=False) for s in slots}
        return {slot_id: fut.result() for slot_id, fut in futures.items()}


def _effective_five_hour_pct(lane_data: dict[str, Any]) -> int | float | None:
    """Return five_hour_pct, or 100 for untouched accounts (weekly_pct == 100, five_hour_pct is None).

    Unused/freshly-reset AGY accounts report Weekly: 100% without a Five Hour window until
    their first prompt; treating five_hour_pct=None as 0 falsely marks a 100% reserve exhausted.
    """
    if not isinstance(lane_data, dict):
        return None
    fh = lane_data.get("five_hour_pct")
    if isinstance(fh, (int, float)) and not isinstance(fh, bool) and math.isfinite(fh):
        return fh
    wk = lane_data.get("weekly_pct")
    if isinstance(wk, (int, float)) and not isinstance(wk, bool) and math.isfinite(wk) and wk >= 100:
        return 100
    return None


def _recommend_slot(accounts: list[dict[str, Any]], lane: str) -> str | None:
    healthy = [a for a in accounts if a["auth_state"] == AUTH_OK and a["lanes"][lane]["weekly_pct"] is not None]
    strict = [
        a
        for a in healthy
        if a["lanes"][lane]["weekly_pct"] >= FLOOR_PCT
        and (_effective_five_hour_pct(a["lanes"][lane]) or 0) >= FEFO_FIVE_HOUR_MIN_PCT
    ]
    if strict:
        best = min(
            strict,
            key=lambda a: iso_to_epoch(a["lanes"][lane]["weekly_reset"]) or float("inf"),
        )
        return best["id"]
    if healthy:
        best = max(healthy, key=lambda a: _effective_five_hour_pct(a["lanes"][lane]) or -1)
        return best["id"]
    return None


POOL_HISTORY_WINDOW_S = 86_400
POOL_HISTORY_RETENTION_S = 90_000
POOL_HISTORY_MIN_SAMPLE_GAP_S = 300
POOL_HISTORY_MAX_SAMPLES = 720


def _extract_pool_history_slots(accounts: list[dict[str, Any]], lane: str) -> dict[str, dict[str, Any]]:
    slots: dict[str, dict[str, Any]] = {}
    for acc in accounts:
        slot_id = acc.get("id")
        if not isinstance(slot_id, str) or not slot_id or acc.get("auth_state") != AUTH_OK:
            continue
        lane_data = (acc.get("lanes") or {}).get(lane) or {}
        wk = lane_data.get("weekly_pct")
        if not isinstance(wk, (int, float)) or isinstance(wk, bool) or not math.isfinite(wk):
            continue
        rst = lane_data.get("weekly_reset")
        slots[slot_id] = {
            "w": round(float(wk), 2),
            "r": rst if isinstance(rst, str) and rst else None,
        }
    return slots


def _load_pool_history_samples(path: Path, now: float) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("samples"), list):
        return []
    cutoff = now - POOL_HISTORY_RETENTION_S
    cleaned: list[dict[str, Any]] = []
    for item in doc["samples"]:
        if not isinstance(item, dict):
            continue
        ts = item.get("ts")
        slots = item.get("slots")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not isinstance(slots, dict):
            continue
        if ts < cutoff or ts > now + 60:
            continue
        valid_slots: dict[str, dict[str, Any]] = {}
        for sid, sdata in slots.items():
            if not isinstance(sid, str) or not isinstance(sdata, dict):
                continue
            w = sdata.get("w")
            r = sdata.get("r")
            if isinstance(w, (int, float)) and not isinstance(w, bool) and math.isfinite(w):
                valid_slots[sid] = {"w": float(w), "r": r if isinstance(r, str) else None}
        if valid_slots:
            cleaned.append({"ts": float(ts), "slots": valid_slots})
    cleaned.sort(key=lambda entry: entry["ts"])
    return cleaned[-POOL_HISTORY_MAX_SAMPLES:]


def _slot_delta_consumed(prev: dict[str, Any], curr: dict[str, Any]) -> tuple[float, bool]:
    """Return (consumed_delta_pct, update_baseline) between two healthy observations of one slot."""
    w_prev = float(prev["w"])
    w_curr = float(curr["w"])
    r_prev = iso_to_epoch(prev.get("r"))
    r_curr = iso_to_epoch(curr.get("r"))
    if r_prev is not None and r_curr is not None:
        reset_happened = (r_curr - r_prev) > 3600
    else:
        reset_happened = w_curr >= 95.0 and w_curr > w_prev + 20.0
    if reset_happened:
        return max(0.0, 100.0 - w_curr), True
    if w_curr <= w_prev:
        return w_prev - w_curr, True
    # Upward API correction/jitter within the same reset cycle: zero phantom burn, advance baseline to curr.
    return 0.0, True


def compute_pool_burn_24h(samples: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """Compute rolling <=24h pool consumption across slot switches and weekly resets."""
    if not samples:
        return {"consumed_pct": 0.0, "span_seconds": 0}
    cutoff = now - POOL_HISTORY_WINDOW_S
    before = [s for s in samples if s["ts"] <= cutoff]
    after = [s for s in samples if s["ts"] > cutoff]
    if not after:
        return {"consumed_pct": 0.0, "span_seconds": 0}

    total_consumed = 0.0
    last_seen: dict[str, dict[str, Any]] = {}

    if before:
        anchor = before[-1]
        first = after[0]
        dt_total = first["ts"] - anchor["ts"]
        frac = ((first["ts"] - cutoff) / dt_total) if dt_total > 1e-6 else 1.0
        frac = max(0.0, min(1.0, frac))
        for sid, sdata in anchor["slots"].items():
            last_seen[sid] = sdata
        for sid, cdata in first["slots"].items():
            if sid in last_seen:
                delta, advance = _slot_delta_consumed(last_seen[sid], cdata)
                total_consumed += delta * frac
                if advance:
                    last_seen[sid] = cdata
            else:
                last_seen[sid] = cdata
        seq = after[1:]
        start_ts = cutoff
    else:
        for sid, cdata in after[0]["slots"].items():
            last_seen[sid] = cdata
        seq = after[1:]
        start_ts = after[0]["ts"]

    for sample in seq:
        for sid, cdata in sample["slots"].items():
            if sid in last_seen:
                delta, advance = _slot_delta_consumed(last_seen[sid], cdata)
                total_consumed += delta
                if advance:
                    last_seen[sid] = cdata
            else:
                last_seen[sid] = cdata

    span_s = max(0, min(POOL_HISTORY_WINDOW_S, int(round(now - start_ts))))
    return {
        "consumed_pct": round(total_consumed, 2),
        "span_seconds": span_s,
    }


def _pool_history_path(provider: str, lane: str) -> Path:
    return state_dir() / f"pool-burn-history-{provider}-{lane}.json"


def _update_or_read_pool_burn_24h(
    provider: str,
    lane: str,
    accounts: list[dict[str, Any]],
    now: float,
    *,
    persist: bool,
) -> dict[str, Any]:
    path = _pool_history_path(provider, lane)
    samples = _load_pool_history_samples(path, now)
    curr_slots = _extract_pool_history_slots(accounts, lane)
    if curr_slots:
        prev_w = {k: v["w"] for k, v in samples[-1]["slots"].items()} if samples else None
        curr_w = {k: v["w"] for k, v in curr_slots.items()}
        should_append = (
            not samples
            or (now - samples[-1]["ts"]) >= POOL_HISTORY_MIN_SAMPLE_GAP_S
            or prev_w != curr_w
        )
        working = [*samples, {"ts": round(float(now), 3), "slots": curr_slots}] if should_append else samples
        if persist and should_append:
            kept = [s for s in working if s["ts"] >= now - POOL_HISTORY_RETENTION_S][-POOL_HISTORY_MAX_SAMPLES:]
            try:
                atomic_write(
                    path,
                    (json.dumps({"version": 1, "samples": kept}, separators=(",", ":")) + "\n").encode("utf-8"),
                    owner_only=True,
                )
            except OSError:
                pass
    else:
        working = samples
    return compute_pool_burn_24h(working, now)


def _effective_lane(
    accounts: list[dict[str, Any]],
    lane: str,
    active_id: str | None,
    now: float,
    *,
    provider: str = "agy",
    rolling_24h: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pooled = [a for a in accounts if a["auth_state"] == AUTH_OK and a["lanes"][lane]["weekly_pct"] is not None]
    spendable = [
        a for a in pooled
        if (a["lanes"][lane]["weekly_pct"] or 0) > 0 and (_effective_five_hour_pct(a["lanes"][lane]) or 0) > 0
    ]
    refill_candidates = [
        iso_to_epoch(a["lanes"][lane]["weekly_reset"])
        for a in pooled
        if a["id"] != active_id
    ] if len(pooled) >= 2 else []
    refill_candidates = [c for c in refill_candidates if c is not None]
    next_refill = min(refill_candidates) if refill_candidates else None
    bridge_days = max((next_refill - now) / DAY_S, 0.25) if next_refill is not None else 7.0
    bridge_sum = sum(max(0, a["lanes"][lane]["weekly_pct"] - FLOOR_PCT) for a in pooled)
    bridge = round(bridge_sum / bridge_days, 1) if pooled else 0.0
    steady = round(len(pooled) * (100 - FLOOR_PCT) / 7.0, 1)
    r24 = rolling_24h if rolling_24h is not None else _update_or_read_pool_burn_24h(provider, lane, accounts, now, persist=False)
    return {
        "pooled_count": len(pooled),
        "spendable_count": len(spendable),
        "effective_weekly_pct": max(a["lanes"][lane]["weekly_pct"] for a in pooled) if pooled else None,
        "next_refill_at": utc_iso(next_refill) if next_refill is not None else None,
        "bridge_daily_pct": bridge,
        "steady_daily_pct": steady,
        "sustainable_daily_pct": round(min(bridge, steady), 1),
        "recommended_slot_fefo": _recommend_slot(accounts, lane),
        "rolling_24h": r24 if len(pooled) >= 2 else None,
    }


def build_snapshot(
    adapter: AgyAdapter,
    block: dict[str, Any],
    probes: dict[str, dict[str, Any]],
    now: float,
    heal_result: str,
) -> dict[str, Any]:
    active_id = block.get("active_account")
    accounts: list[dict[str, Any]] = []
    for slot in block["slots"]:
        if slot.get("state") != ACTIVE:
            continue
        probe = probes.get(slot["id"], {"auth_state": AUTH_UNAVAILABLE, "lanes": {}})
        lanes = {
            lane: {"five_hour_pct": None, "five_hour_reset": None, "weekly_pct": None, "weekly_reset": None}
            for lane in adapter.lanes
        }
        for lane, data in probe.get("lanes", {}).items():
            if lane in lanes:
                lanes[lane].update(data)
        accounts.append({
            "id": slot["id"],
            "label": slot.get("label"),
            "email": slot.get("email"),
            "state": ACTIVE,
            "is_active": slot["id"] == active_id,
            "auth_state": probe["auth_state"],
            "lanes": lanes,
        })
    provider_out = {
        "active_account": active_id,
        "switch_epoch": block.get("switch_epoch"),
        "primary_lane": adapter.primary_lane,
        "accounts": accounts,
        "effective": {
            "lanes": {lane: _effective_lane(accounts, lane, active_id, now) for lane in adapter.lanes}
        },
    }
    return {"version": 1, "updated_epoch": int(now), "heal": heal_result, "providers": {adapter.name: provider_out}}


def fetch_provider_status(
    adapter: AgyAdapter,
    *,
    write_quotas: bool = False,
    now: float | None = None,
    heal: bool = True,
) -> dict[str, Any]:
    current = time.time() if now is None else now
    with switch_lock():
        # heal=False bleibt rein lesend (Dry-Run): heal_locked würde Live-Token und Profile verändern.
        heal_result = heal_locked(adapter) if heal else heal_preview(adapter)
        block = copy.deepcopy(provider_block(load_registry(), adapter))
    # Probes laufen bewusst ohne Lock: agy -p /usage kann bis 12 s dauern.
    active_slots = [s for s in block["slots"] if s.get("state") == ACTIVE]
    # Bei heal=True bleibt der 2-Argument-Aufruf für bestehende Test-Monkeypatches kompatibel.
    probes = probe_slots(adapter, active_slots) if heal else probe_slots(adapter, active_slots, prune_logs=False)
    snapshot = build_snapshot(adapter, block, probes, current, heal_result)
    if write_quotas:
        # Ein parallel laufendes retire oder use hat die Auswertung während der Probes überholt. Dann wird
        # nichts geschrieben: ein überholter Snapshot könnte einen ausgemusterten Slot wieder als gesund melden.
        with switch_lock():
            if copy.deepcopy(provider_block(load_registry(), adapter)) != block:
                snapshot["registry_changed"] = True
                return snapshot
            prov_accounts = snapshot["providers"][adapter.name]["accounts"]
            for lane in adapter.lanes:
                r24 = _update_or_read_pool_burn_24h(adapter.name, lane, prov_accounts, current, persist=True)
                eff_lane = snapshot["providers"][adapter.name]["effective"]["lanes"][lane]
                eff_lane["rolling_24h"] = r24 if eff_lane["pooled_count"] >= 2 else None
            atomic_write(
                state_dir() / "quotas.json",
                (json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                owner_only=True,
            )
    return snapshot


def _einzeiler(text: object, limit: int = 160) -> str:
    """Fremdtext für die Ausgabe: eine Zeile ohne Steuerzeichen, höchstens `limit` Zeichen."""
    roh = str(text)[: limit * 20]
    # Leerraum zuerst: Zeilenumbruch und Tab sind selbst `Cc` und sollen Wörter weiter trennen.
    sauber = "".join(
        " " if c.isspace() else c for c in roh if c.isspace() or unicodedata.category(c) not in ("Cc", "Cf")
    )
    return " ".join(sauber.split())[:limit]


def _partition_blocked_entries(
    blocked_map: dict[Any, Any], live_pane_ids: set[str], agy_pane_ids: set[str]
) -> tuple[list[tuple[Any, Any]], list[tuple[Any, Any]]]:
    """Teilt `blocked` in (lebend, geister); Unklares gilt fail-closed als lebend."""
    alive: list[tuple[Any, Any]] = []
    ghosts: list[tuple[Any, Any]] = []
    for pane_id, entry in blocked_map.items():
        if (
            not isinstance(pane_id, str)
            or not pane_id.strip()
            or pane_id != pane_id.strip()
            or not isinstance(entry, dict)
            or pane_id in live_pane_ids
            or pane_id in agy_pane_ids
        ):
            alive.append((pane_id, entry))
        else:
            ghosts.append((pane_id, entry))
    return alive, ghosts


def _living_pane_ids(
    herdr: Any = None, root: Path | None = None
) -> tuple[set[str] | None, set[str] | None, str | None]:
    """Nur lesend: Pane-IDs aus Herdr und aus laufenden AGY-Prozessen; bei Fehler (None, None, Grund)."""
    try:
        panes = (herdr if herdr is not None else HerdrCli()).pane_list()
        if not isinstance(panes, list) or not all(isinstance(p, dict) for p in panes):
            raise ValueError("herdr pane list lieferte keine Liste von Panes")
        records = scan_agy_processes(root or proc_root())
        herdr_ids, agy_ids = (
            {r["pane_id"] for r in rows if isinstance(r.get("pane_id"), str) and r["pane_id"].strip()}
            for rows in (panes, records)
        )
    except Exception as exc:  # Anzeigepflege: Keine Ausnahme darf cmd_status abbrechen.
        return None, None, f"{type(exc).__name__}: {_einzeiler(exc)}"
    return herdr_ids, agy_ids, None


def cmd_status(adapter: AgyAdapter, as_json: bool, write_quotas: bool, herdr: Any = None) -> str:
    snapshot = fetch_provider_status(adapter, write_quotas=write_quotas)
    if as_json:
        return json.dumps(snapshot, indent=2, ensure_ascii=False)
    prov = snapshot["providers"][adapter.name]
    lines = [f"Aktiv: {prov['active_account'] or '-'} (Heal: {snapshot['heal']})"]
    for acc in prov["accounts"]:
        gem = acc["lanes"][adapter.primary_lane]
        lines.append(
            f"  {acc['id']} ({acc['label']}): auth={acc['auth_state']} "
            f"Woche={gem['weekly_pct']}% 5h={gem['five_hour_pct']}%"
        )
    eff = prov["effective"]["lanes"][adapter.primary_lane]
    lines.append(f"Empfehlung (FEFO): {eff['recommended_slot_fefo'] or '-'}")
    blocked_state = _load_blocked_stale_state()
    blocked_map = blocked_state.get("blocked") or {}
    handover_map = blocked_state.get("pending_handover") or {}
    probe_error: str | None = None
    if blocked_map:
        shown, ghosts = list(blocked_map.items()), []
        live_ids, agy_ids, probe_error = _living_pane_ids(herdr)
        if probe_error is None:
            shown, ghosts = _partition_blocked_entries(blocked_map, live_ids, agy_ids)
        if shown:
            lines.append(f"Blockierte Alt-Panes ({len(shown)}):")
            for pid_key, info in sorted(shown):
                if not isinstance(info, dict):
                    lines.append(f"  {pid_key}: Eintrag unlesbar")
                    continue
                lbl = info.get("tab_label") or pid_key
                blockers = info.get("blockers")
                blockers = blockers if isinstance(blockers, list) else []
                reasons = ", ".join(str(b) for b in blockers) or str(info.get("reason") or "blocked")
                lines.append(f"  {lbl} ({pid_key}): {reasons}")
        if ghosts:
            ids = sorted(pane_id for pane_id, _ in ghosts)
            ghost_ids = ", ".join(ids[:20])
            if len(ids) > 20:
                ghost_ids += f", … (+{len(ids) - 20} weitere)"
            lines.append(f"Geschlossene Alt-Panes ohne lebenden Prozess ({len(ghosts)}): {ghost_ids}")
    if handover_map:
        lines.append(f"Offene Drain-Handovers ({len(handover_map)}):")
        for pid_key, info in sorted(handover_map.items()):
            if not isinstance(info, dict):
                lines.append(f"  {pid_key}: Eintrag unlesbar")
                continue
            lines.append(f"  {pid_key}: status={info.get('status')}")
    if probe_error is not None:
        lines.append(f"Hinweis: lebende Panes nicht ermittelbar ({probe_error}); Alt-Panes ungeprüft.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# stale-panes: agy-Prozesse, die vor dem letzten Kontowechsel gestartet wurden
# ---------------------------------------------------------------------------


def _read_btime(root: Path) -> int:
    try:
        for line in (root / "stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except (OSError, ValueError) as exc:
        raise CliError(f"/proc/stat nicht lesbar: {exc}", 3) from exc
    raise CliError("btime fehlt in /proc/stat.", 3)


def _herdr_env(entry: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        raw = (entry / "environ").read_bytes()
    except OSError:
        return result
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep and key in (b"HERDR_PANE_ID", b"HERDR_TAB_ID"):
            result[key.decode()] = value.decode(errors="replace")
    return result


def _cmd_option(argv: list[str], name: str) -> str | None:
    """Wert einer Option in `--name wert` oder `--name=wert`."""
    for idx, arg in enumerate(argv):
        if arg == name:
            return argv[idx + 1] if idx + 1 < len(argv) else None
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def scan_agy_processes(root: Path, clk_tck: int | None = None) -> list[dict[str, Any]]:
    """Alle agy-Prozesse aus /proc mit Startzeit, Pane, Konversation, Modell und cwd."""
    btime = _read_btime(root)
    ticks = clk_tck or os.sysconf("SC_CLK_TCK")
    records: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        try:
            argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
            raw_stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not argv or os.path.basename(argv[0]) != "agy":
            continue
        # comm kann Leerzeichen und Klammern enthalten: am letzten ')' splitten.
        fields = raw_stat[raw_stat.rfind(")") + 2:].split()
        try:
            # Bruchteile der Sekunde bleiben erhalten: der Vergleich mit switch_epoch braucht die Reihenfolge.
            start_epoch = btime + int(fields[19]) / ticks
        except (IndexError, ValueError):
            continue
        conversation = _cmd_option(argv, "--conversation")
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            cwd = None
        env = _herdr_env(entry)
        records.append({
            "pid": int(entry.name),
            "start_epoch": start_epoch,
            "conversation_id": conversation,
            "model": _cmd_option(argv, "--model") or _cmd_option(argv, "-m"),
            "cwd": cwd,
            "pane_id": env.get("HERDR_PANE_ID"),
            "tab_id": env.get("HERDR_TAB_ID"),
            "cmdline_kind": "conversation" if conversation else "interactive",
        })
    return records


def find_stale_panes(root: Path, switch_epoch: int | None, clk_tck: int | None = None) -> list[dict[str, Any]]:
    if switch_epoch is None:
        return []
    found: list[dict[str, Any]] = []
    for rec in scan_agy_processes(root, clk_tck):
        if rec["start_epoch"] >= switch_epoch:
            continue
        found.append({
            "pid": rec["pid"],
            "start_epoch": rec["start_epoch"],
            "switch_epoch": switch_epoch,
            "conversation_id": rec["conversation_id"],
            "pane_id": rec["pane_id"],
            "tab_id": rec["tab_id"],
            "cmdline_kind": rec["cmdline_kind"],
        })
    return found


# ---------------------------------------------------------------------------
# bounce-stale: In-Place-Warm-Bounce einer Pane mit veraltetem agy-Prozess
# ---------------------------------------------------------------------------

BOUNCE_MAX_BYTES = 150 * 1024 * 1024
BOUNCE_HARD_MAX_BYTES = 1024 * 1024 * 1024
BOUNCE_EXIT_TIMEOUT_S = 15.0
BOUNCE_START_TIMEOUT_S = 60.0
BOUNCE_SHELL_TIMEOUT_S = 10.0
HERDR_BIN_DEFAULT = str(Path.home() / ".local" / "bin" / "herdr")
CONVERSATION_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MODEL_RE = re.compile(r"[a-zA-Z0-9._:/-]{1,80}")
SHELL_NAMES = frozenset({"zsh", "bash", "sh"})
READY_PANE_STATUSES = frozenset({"idle", "done"})
HERDR_CHAT_DEFAULT = str(
    Path.home() / ".codex" / "skills" / "herdr-project-orchestration" / "scripts" / "herdr_chat.py"
)
WAKEUP_BETREFF = "Konto-Wechsel abgeschlossen: Arbeit fortsetzen"
WAKEUP_TEXT = ("Konto-Wechsel abgeschlossen — bitte unterbrochene Arbeit fortsetzen "
               "und ungelesene Briefkasten-Nachrichten abarbeiten.")
WAKEUP_TIMER_TEXT = ("Konto-Wechsel abgeschlossen — die Sitzung wurde auf das aktive Konto neu gestartet "
                     "(laufender In-Process-Timer wurde dabei beendet). Bitte ggf. Timer/Beobachtung prüfen "
                     "und ausstehende Arbeit fortsetzen.")
WAKEUP_SENDER_LABEL = "Briefkasten › llm-account"
WAKEUP_BANNER = "esc to dismiss"
WAKEUP_READY_TIMEOUT_S = 20.0
WAKEUP_WORK_TIMEOUT_S = 10.0
AGY_MODE_IDLE_HINTS = (
    "auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "plan mode: read-only planning (shift+tab to cycle)",
    "manual mode: confirm all edits & commands (shift+tab to cycle)",
)
COMPOSER_EXACT_IDLE_HINTS = frozenset({
    "resend your message to try again",
    "ask codex to do anything",
    "ask anything",
    "type your message",
    "type your message...",
    *AGY_MODE_IDLE_HINTS,
})
AGY_TRUNCATED_TAIL_RE = re.compile(r"^(.+?)(?:\.\.\.|…)$")
AGY_UNSUBMITTED_ATTACHMENT_RE = re.compile(
    r"(?:📎[^\n]*\battached\b|\[(?:Image|Media|Attachment|File)\s*#\d+\]|\buploaded_media_\d+\b)",
    re.IGNORECASE,
)
# Hugo-Rollenmodell (`role-classifications-v1` + `session-rotation.json`):
# Generell keine Unantastbarkeit nach Tab- oder Pane-Namen; die Rolle bestimmt nur die Wechsel-Reihenfolge.
ROLE_CLASSIFICATIONS_SCHEMA = "role-classifications-v1"
HUGO_VALID_PROFILES = frozenset({
    "c1_mother",
    "c2_mother",
    "mother",
    "standing_or_parallel_architect",
    "default_session",
    "direct_chat",
})
ROLE_BOUNCE_PRIORITY: dict[str, int] = {
    "default_session": 0,
    "standing_or_parallel_architect": 1,
    "c1_mother": 2,
    "c2_mother": 2,
    "mother": 2,
    "direct_chat": 2,
}
_ROLE_GEN_RE = re.compile(
    r"[\(\[\{]\s*gen(?:eration)?\.?\s*\d+\s*[\)\]\}]|(?:(?<=_)|\b)gen(?:eration)?\.?\s*\d+(?:(?=_)|\b)",
    re.IGNORECASE,
)
_ROLE_ABGELOEST_RE = re.compile(r"[\(\[\{]\s*abgel[oö]st\s*[\)\]\}]", re.IGNORECASE)
_ROLE_WORKSPACE_PREFIX_RE = re.compile(r"\s*[›»]\s*|\s+>\s+")
_ROLE_SAFE_STEM_RE = re.compile(r"[^a-z0-9_-]+")
_ROLE_MULTI_DASH_RE = re.compile(r"-{2,}")
_ROLE_RESERVED_STEMS = frozenset({"gen", "nr1", "simon", "unassigned", "unknown"})
_ROLE_UMLAUT_TRANS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
MAX_ROLE_LABEL_CHARS = 256
BOUNCE_REASONS = ("switch_epoch", "auth_401", "quota_reached", "manual")
QUOTA_SNAPSHOT_FILE = "quotas.json"
QUOTA_MAX_AGE_S = 300.0
ANTI_LOOP_COOLDOWN_S = 1800.0
FOCUSED_IDLE_SETTLE_S = 30.0
ANTI_LOOP_STATE_FILE = "bounce-state.json"
ANTI_LOOP_LOCK_FILE = "bounce-state.lock"
QUIET_RECHECK_S = 2.0
HARNESS_INFRA_NAMES = frozenset({"mcp", "language_server", "statusline.sh"})
ACTIVE_TURN_RE = re.compile(r"esc to (?:interrupt|cancel)", re.IGNORECASE)
ACTIVE_STATUS_RE = re.compile(r"esc to (?:interrupt|cancel)|\b[1-9]\d* task\(s\)|\brunning\b", re.IGNORECASE)
TASK_COUNT_RE = re.compile(r"\b[1-9]\d* task\(s\)", re.IGNORECASE)
AGY_IDLE_SHORTCUTS_RE = re.compile(r"\?\s+for shortcuts\b", re.IGNORECASE)
AGY_TASK_ENTRY_RE = re.compile(r"^\s*●\s+\[\d{2}:\d{2}:\d{2}\]\s+(.*)$")
AGY_RUNNING_TOOL_RE = re.compile(r"^\s*●\s+Running\b", re.IGNORECASE)
AGY_TIMER_ONLY_TASK_RE = re.compile(r"\b(?:timer|cron|schedule)\b", re.IGNORECASE)
AGY_CRON_STEP_RE = re.compile(r"\*/\d+")
AUTH_401_RE = re.compile(
    r"\b(?:HTTP[/\s]*401|status(?:\s+code)?[:=\s]+401|error[:\s]+401|401\s+Unauthorized)\b"
    r"|UNAUTHENTICATED|invalid_grant|Unauthorized",
    re.IGNORECASE,
)
PRIMARY_QUOTA_REACHED_RE = re.compile(
    r"Individual quota reached|Model quota limit exceeded",
    re.IGNORECASE,
)
QUOTA_REACHED_RE = re.compile(
    r"Individual quota reached|Third-party quota reached|Model quota limit exceeded",
    re.IGNORECASE,
)
REPLAY_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
BRIEFKASTEN_DEFAULT = "~/.local/state/herdr/briefkasten"


class HerdrCli:
    """Dünne Hülle um die herdr-CLI. Tests ersetzen sie durch einen Fake."""

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or os.environ.get("HERDR_BIN_PATH") or HERDR_BIN_DEFAULT

    def _run(self, *args: str) -> str:
        try:
            proc = subprocess.run([self.binary, *args], capture_output=True, text=True, timeout=20, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise CliError(f"herdr {' '.join(args[:2])} nicht ausführbar: {exc}", 5) from exc
        if proc.returncode != 0:
            raise CliError(f"herdr {' '.join(args[:2])} schlug fehl: {proc.stderr.strip()[:200]}", 5)
        return proc.stdout

    def pane_list(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self._run("pane", "list"))["result"]["panes"]
        except (ValueError, KeyError, TypeError) as exc:
            raise CliError(f"herdr pane list lieferte unerwartetes JSON: {exc}", 5) from exc

    def tab_label(self, tab_id: str) -> str | None:
        try:
            return json.loads(self._run("tab", "get", tab_id))["result"]["tab"]["label"]
        except (ValueError, KeyError, TypeError):
            return None

    def screen_text(self, pane_id: str) -> str:
        return self._run("pane", "read", pane_id, "--source", "visible")

    def foreground_names(self, pane_id: str) -> list[str]:
        try:
            data = json.loads(self._run("pane", "process-info", "--pane", pane_id))
            return [p.get("name", "") for p in data["result"]["process_info"]["foreground_processes"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise CliError(f"herdr pane process-info lieferte unerwartetes JSON: {exc}", 5) from exc

    def run(self, pane_id: str, text: str) -> None:
        self._run("pane", "run", pane_id, text)

    def send_keys(self, pane_id: str, key: str) -> None:
        self._run("pane", "send-keys", pane_id, key)


def canonical_role_stem(raw: Any) -> str:
    """Stabiler Hugo-Rollenstamm aus Tab-Label/Rollenname (identisch zu mothr role_classification_gate)."""
    text = raw if isinstance(raw, str) else str(raw or "")
    if len(text) > MAX_ROLE_LABEL_CHARS:
        return ""
    text = text.strip()
    if not text:
        return ""
    text = text.split("__", 1)[1] if "__" in text else text
    text = _ROLE_ABGELOEST_RE.sub(" ", _ROLE_GEN_RE.sub(" ", _ROLE_WORKSPACE_PREFIX_RE.split(text)[-1]))
    norm = " ".join(text.lower().translate(_ROLE_UMLAUT_TRANS).replace("_", " ").replace("-", " ").split())
    stem = _ROLE_MULTI_DASH_RE.sub("-", _ROLE_SAFE_STEM_RE.sub("-", norm.replace(" ", "-"))).strip("-_")
    if not stem or len(stem) > 64 or not re.search(r"[a-z]", stem) or stem in _ROLE_RESERVED_STEMS:
        return ""
    return stem


def _role_classifications_path() -> Path | None:
    override = os.environ.get("LLM_ACCOUNT_ROLE_CLASSIFICATIONS_PATH")
    if override is not None:
        text = override.strip()
        return Path(text).expanduser() if text else None
    if os.environ.get("PYTEST_CURRENT_TEST", "").strip():
        return None
    return Path(DEFAULT_ROLE_CLASSIFICATIONS_FILE).expanduser()


def _rotation_config_path() -> Path | None:
    override = os.environ.get("LLM_ACCOUNT_ROTATION_CONFIG_PATH")
    if override is not None:
        text = override.strip()
        return Path(text).expanduser() if text else None
    if os.environ.get("PYTEST_CURRENT_TEST", "").strip():
        return None
    return Path(DEFAULT_ROTATION_CONFIG_FILE).expanduser()


def _load_hugo_role_maps_checked() -> tuple[tuple[dict[str, str], dict[str, str], tuple[str, ...]], str | None]:
    """Liest Hugo-Klassifizierungen + optionale Rotation-Overrides fail-soft inkl. Fehlerhinweis."""
    classifications: dict[str, str] = {}
    overrides: dict[str, str] = {}
    families: list[str] = []
    errors: list[str] = []
    try:
        cls_path = _role_classifications_path()
        if cls_path is not None and os.path.lexists(cls_path):
            doc = _read_json_nofollow(cls_path)
            if not isinstance(doc, dict):
                errors.append("role_classifications_unreadable")
            elif doc.get("schema") != ROLE_CLASSIFICATIONS_SCHEMA or not isinstance(doc.get("classifications"), dict):
                errors.append("role_classifications_bad_schema")
            else:
                for stem, entry in doc["classifications"].items():
                    if not isinstance(stem, str) or not isinstance(entry, dict):
                        continue
                    prof = entry.get("profile")
                    if isinstance(prof, str) and prof in HUGO_VALID_PROFILES:
                        classifications[canonical_role_stem(stem) or stem] = prof
        rot_path = _rotation_config_path()
        if rot_path is not None and os.path.lexists(rot_path):
            rot_doc = _read_json_nofollow(rot_path)
            if not isinstance(rot_doc, dict):
                errors.append("rotation_config_unreadable")
            else:
                raw_ov = rot_doc.get("role_profile_overrides")
                if isinstance(raw_ov, dict):
                    for stem, prof in raw_ov.items():
                        if isinstance(stem, str) and isinstance(prof, str) and prof in HUGO_VALID_PROFILES:
                            overrides[canonical_role_stem(stem) or stem] = prof
                raw_fam = rot_doc.get("role_profile_override_families")
                if isinstance(raw_fam, list):
                    for fam in raw_fam:
                        if isinstance(fam, str):
                            c_fam = canonical_role_stem(fam)
                            if c_fam:
                                families.append(c_fam)
    except Exception as exc:
        errors.append(f"role_map_load_error:{type(exc).__name__}")
    return (classifications, overrides, tuple(families)), ("; ".join(errors) if errors else None)


def _load_hugo_role_maps() -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """Liest Hugo-Klassifizierungen + optionale Rotation-Overrides fail-soft (kein Crash bei fehlender Datei)."""
    maps, _err = _load_hugo_role_maps_checked()
    return maps


def resolve_role_profile(
    label: str | None,
    *,
    role_maps: tuple[dict[str, str], dict[str, str], tuple[str, ...]] | None = None,
) -> tuple[str, str]:
    """Ordnet ein Tab-Label über Hugos Rollenstamm einem Profil zu (Fallback: default_session, nie unantastbar)."""
    stem = canonical_role_stem(label)
    if not stem:
        return "", "default_session"
    classifications, overrides, families = role_maps if role_maps is not None else _load_hugo_role_maps()
    # Vorrang wie in mothr: Konfiguration (role_profile_overrides + Familien) schlägt Selbstklassifizierung/Fallback.
    if stem in overrides:
        return stem, overrides[stem]
    for fam in families:
        if stem == fam or stem.startswith(f"{fam}-") or stem.startswith(f"{fam}_"):
            if fam in overrides:
                return stem, overrides[fam]
    if stem in classifications:
        return stem, classifications[stem]
    return stem, "default_session"


def role_bounce_priority(profile: str) -> int:
    """Wechsel-Reihenfolge nach Rolle: erst default_session (0), dann Architekten (1), zuletzt Mütter/Direct (2)."""
    return ROLE_BOUNCE_PRIORITY.get(profile, 0)


def focus_blockers(pane: dict[str, Any], allow_focused: bool) -> list[str]:
    """Bedingung 3: nur `focused == false` ist frei. Ein fehlendes Feld gilt als unbekannt (fail-closed)."""
    focused = pane.get("focused")
    if focused is True:
        return [] if allow_focused else ["pane_focused"]
    if focused is False:
        return []
    return ["focus_unbekannt"]


def _read_status(entry: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        text = (entry / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            result[key.strip()] = value.strip()
    return result


def _children_file_pids(root: Path, pid: int) -> set[int]:
    kids: set[int] = set()
    try:
        task_dirs = list((root / str(pid) / "task").iterdir())
    except OSError:
        return kids
    for tid in task_dirs:
        try:
            raw = (tid / "children").read_text(encoding="utf-8").split()
        except OSError:
            continue
        kids.update(int(x) for x in raw if x.isdigit())
    return kids


def _is_harness_infra(name: str, argv: list[str]) -> bool:
    candidates = {name} | {os.path.basename(a) for a in argv[:2]}
    return any(
        c in HARNESS_INFRA_NAMES or c.startswith("mcp-") or c.startswith("language_server")
        for c in candidates
    )


def _read_proc_io_write_bytes(entry: Path) -> int | None:
    try:
        for line in (entry / "io").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("write_bytes:"):
                val = line.split(":", 1)[1].strip()
                if val.isdigit():
                    return int(val)
    except OSError:
        return None
    return None


def _read_proc_identity(root: Path, pid: int) -> tuple[int | None, int | None]:
    """Liest (pgid, start_ticks) aus /proc/<pid>/stat für PID-Reuse- und PGID-Schutz."""
    entry = root / str(pid)
    try:
        raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        fields = raw[raw.rfind(")") + 2:].split()
        pgid = int(fields[2])
        start_ticks = int(fields[19])
        return pgid, start_ticks
    except (OSError, IndexError, ValueError):
        return None, None


def _describe_descendant(root: Path, pid: int, btime: int, ticks: int, now: float) -> tuple[dict[str, Any] | None, bool]:
    """Liefert (descendant_record | None, is_harness_infra). Bei Infra wird der Teilbaum abgeschnitten."""
    entry = root / str(pid)
    status = _read_status(entry)
    if status.get("State", "").startswith("Z"):
        return None, False  # Zombie: beendet, nur noch Eintrag in der Prozesstabelle
    try:
        argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
    except OSError:
        argv = []
    name = status.get("Name", "")
    if _is_harness_infra(name, argv):
        return None, True
    cpu_s = age_s = 0.0
    pgid: int | None = None
    start_ticks: int | None = None
    try:
        raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        fields = raw[raw.rfind(")") + 2:].split()
        pgid = int(fields[2])
        cpu_s = (int(fields[11]) + int(fields[12])) / ticks
        start_ticks = int(fields[19])
        age_s = max(0.0, now - (btime + start_ticks / ticks))
    except (OSError, IndexError, ValueError):
        pass
    try:
        cwd: str | None = os.readlink(entry / "cwd")
    except OSError:
        cwd = None
    io_write_bytes = _read_proc_io_write_bytes(entry)
    return {
        "pid": pid,
        "age_s": round(age_s, 1),
        "cpu_s": round(cpu_s, 2),
        "cmd": (" ".join(argv) or name)[:120],
        "cwd": cwd,
        "pgid": pgid,
        "start_ticks": start_ticks,
        "io_write_bytes": io_write_bytes,
        "name": name,
        "argv": argv[:4],
    }, False


def find_active_descendants(root: Path, agent_pid: int, clk_tck: int | None = None) -> list[dict[str, Any]]:
    """Bedingung 4b: transitiver Nachfahrenbaum ab agent_pid ohne feste Harness-Infrastruktur (Teilbaum abgeschnitten)."""
    ppid_map: dict[int, set[int]] = {}
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        ppid = _read_status(entry).get("PPid", "")
        if ppid.isdigit():
            ppid_map.setdefault(int(ppid), set()).add(int(entry.name))
    btime = _read_btime(root)
    ticks = clk_tck or os.sysconf("SC_CLK_TCK")
    now = time.time()
    found: list[dict[str, Any]] = []
    seen = {agent_pid}
    queue = [agent_pid]
    while queue:
        parent = queue.pop()
        for kid in sorted(ppid_map.get(parent, set()) | _children_file_pids(root, parent)):
            if kid in seen:
                continue
            seen.add(kid)
            rec, is_infra = _describe_descendant(root, kid, btime, ticks, now)
            if is_infra:
                continue  # Feste Harness-Infrastruktur (MCP, Language-Server): Teilbaum nicht weiter durchsuchen.
            queue.append(kid)
            if rec is not None:
                found.append(rec)
    return found


def _send_process_signal(target: int, sig: int) -> bool:
    """Testbare Signal-Kapselung für den geordneten Drain-Shutdown (nie ohne PID-Reuse-/PGID-Prüfung aufrufen)."""
    try:
        os.kill(target, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


def _is_protected_descendant(rec: dict[str, Any]) -> bool:
    """Schützt wartende Sub-Agenten und System-/Git-Locks (über name, argv[:3] und cmd)."""
    tokens: set[str] = set()
    name = str(rec.get("name") or "").strip()
    if name:
        tokens.add(os.path.basename(name))
    argv = rec.get("argv")
    if isinstance(argv, list):
        for item in argv[:3]:
            base = os.path.basename(str(item).strip())
            if base:
                tokens.add(base)
    cmd = str(rec.get("cmd") or "").strip()
    if cmd:
        for part in cmd.split()[:3]:
            base = os.path.basename(part.strip())
            if base:
                tokens.add(base)
    return any(
        tok in DRAIN_PROTECTED_PROCESS_NAMES or tok.startswith("apt-")
        for tok in tokens
    )


def _check_descendants_quiescent(
    root: Path,
    agent_pid: int,
    initial: list[dict[str, Any]],
    *,
    sample_s: float | None = None,
    min_age_s: float = DRAIN_MIN_CHILD_AGE_S,
) -> tuple[bool, str]:
    """Strukturelle Quiescence-Prüfung (2-s-Fenster: write_bytes-Delta == 0, CPU-Delta < 0.1 s, age >= 120 s)."""
    eff_sample_s = DRAIN_QUIESCENCE_SAMPLE_S if sample_s is None else sample_s
    if not initial:
        return False, "no_descendants"
    for rec in initial:
        if _is_protected_descendant(rec):
            return False, f"protected_process:{rec.get('name') or rec.get('cmd', '')[:40]}"
        if float(rec.get("age_s") or 0.0) < min_age_s:
            return False, "descendant_too_young"
    if eff_sample_s > 0:
        time.sleep(eff_sample_s)
    after = find_active_descendants(root, agent_pid)
    if not after:
        return True, "exited_during_sample"
    initial_by_key = {
        (int(r["pid"]), r.get("start_ticks")): r
        for r in initial
    }
    for rec in after:
        if _is_protected_descendant(rec):
            return False, f"protected_process:{rec.get('name') or rec.get('cmd', '')[:40]}"
        if float(rec.get("age_s") or 0.0) < min_age_s:
            return False, "descendant_too_young"
        prev = initial_by_key.get((int(rec["pid"]), rec.get("start_ticks")))
        if prev is None:
            return False, "new_descendant_spawned"
        cpu_delta = max(0.0, float(rec.get("cpu_s") or 0.0) - float(prev.get("cpu_s") or 0.0))
        if cpu_delta >= DRAIN_QUIESCENCE_MAX_CPU_DELTA_S:
            return False, "descendant_cpu_active"
        prev_io = prev.get("io_write_bytes")
        curr_io = rec.get("io_write_bytes")
        if prev_io is not None and curr_io is not None and int(curr_io) > int(prev_io):
            return False, "descendant_io_active"
    return True, "quiescent"


def _signal_descendants_top_down(
    root: Path,
    descendants: list[dict[str, Any]],
    agy_pgid: int | None,
    sig: int,
) -> None:
    """Pre-Order-Signalisierung (Eltern vor Kindern) mit fail-closed (pid, start_ticks)-Identitätsprüfung und PGID-Grenze."""
    signaled_pgids: set[int] = set()
    for rec in descendants:
        pid = int(rec["pid"])
        expected_ticks = rec.get("start_ticks")
        live_pgid, live_ticks = _read_proc_identity(root, pid)
        if expected_ticks is None or live_ticks is None or live_ticks != expected_ticks:
            continue  # Fail-closed PID-Reuse-Schutz: ohne identische start_ticks kein Signal.
        if (
            isinstance(live_pgid, int)
            and live_pgid > 1
            and isinstance(agy_pgid, int)
            and agy_pgid > 1
            and live_pgid != agy_pgid
            and live_pgid not in signaled_pgids
        ):
            signaled_pgids.add(live_pgid)
            _send_process_signal(-live_pgid, sig)
        _send_process_signal(pid, sig)


def _terminate_descendants_safely(
    root: Path,
    agent_pid: int,
    *,
    verified_descendants: list[dict[str, Any]] | None = None,
    term_wait_s: float = DRAIN_SIGTERM_WAIT_S,
    poll_s: float = 0.25,
) -> tuple[bool, list[dict[str, Any]]]:
    """Beendet den geprüften Kindbaum vor /exit geordnet (SIGTERM -> Poll -> Re-Scan SIGKILL -> Verify leer)."""
    agy_pgid, _ = _read_proc_identity(root, agent_pid)
    initial = list(verified_descendants) if verified_descendants is not None else find_active_descendants(root, agent_pid)
    if not initial:
        return True, []
    # Nur geprüfte, nicht-geschützte Prozesse mit valider start_ticks-Identität signalisieren.
    safe_initial = [
        r for r in initial
        if not _is_protected_descendant(r) and r.get("start_ticks") is not None
    ]
    if len(safe_initial) != len(initial):
        return False, []
    snapshot = [
        {
            "pid": int(r["pid"]),
            "cmd": str(r.get("cmd") or ""),
            "cwd": r.get("cwd"),
            "age_s": float(r.get("age_s") or 0.0),
        }
        for r in safe_initial
    ]
    _signal_descendants_top_down(root, safe_initial, agy_pgid, signal.SIGTERM)
    deadline = time.time() + max(0.0, term_wait_s)
    remaining = find_active_descendants(root, agent_pid)
    while remaining and time.time() < deadline:
        time.sleep(min(poll_s, max(0.01, deadline - time.time())))
        remaining = find_active_descendants(root, agent_pid)
    if remaining:
        # Auch beim SIGKILL-Re-Scan nie geschützte Prozesse oder unbekannte Identitäten signalisieren.
        if any(_is_protected_descendant(r) or r.get("start_ticks") is None for r in remaining):
            return False, snapshot
        _signal_descendants_top_down(root, remaining, agy_pgid, signal.SIGKILL)
        if poll_s > 0:
            time.sleep(min(0.5, poll_s))
        remaining = find_active_descendants(root, agent_pid)
    return len(remaining) == 0, snapshot


def _empty_blocked_stale_state() -> dict[str, Any]:
    return {
        "schema": BLOCKED_STALE_SCHEMA,
        "blocked": {},
        "drain_announcements": {},
        "pending_handover": {},
        "escalated_epochs": {},
        "nr1_outbox": [],
    }


def _load_blocked_stale_state() -> dict[str, Any]:
    """Fail-soft Leser für blocked-stale.json (auch für cmd_status / llm-quota)."""
    path = state_dir() / BLOCKED_STALE_FILE
    if not path.exists():
        return _empty_blocked_stale_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_blocked_stale_state()
    if not isinstance(raw, dict):
        return _empty_blocked_stale_state()
    out = _empty_blocked_stale_state()
    for key in ("blocked", "drain_announcements", "pending_handover", "escalated_epochs"):
        val = raw.get(key)
        if isinstance(val, dict):
            out[key] = val
    if isinstance(raw.get("nr1_outbox"), list):
        out["nr1_outbox"] = raw["nr1_outbox"]
    return out


def _save_blocked_stale_state(data: dict[str, Any], *, fail_soft: bool = False) -> bool:
    payload = {
        "schema": BLOCKED_STALE_SCHEMA,
        "blocked": data.get("blocked") if isinstance(data.get("blocked"), dict) else {},
        "drain_announcements": data.get("drain_announcements") if isinstance(data.get("drain_announcements"), dict) else {},
        "pending_handover": data.get("pending_handover") if isinstance(data.get("pending_handover"), dict) else {},
        "escalated_epochs": data.get("escalated_epochs") if isinstance(data.get("escalated_epochs"), dict) else {},
        "nr1_outbox": data.get("nr1_outbox") if isinstance(data.get("nr1_outbox"), list) else [],
    }
    try:
        atomic_write(
            state_dir() / BLOCKED_STALE_FILE,
            (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            owner_only=True,
        )
        return True
    except OSError:
        if fail_soft:
            return False
        raise


def _format_descendant_summary(items: list[dict[str, Any]]) -> str:
    if not items:
        return "(unbekannter Prozess)"
    parts = []
    for item in items[:4]:
        cmd = str(item.get("cmd") or "?").strip()
        cwd = item.get("cwd")
        pid = item.get("pid")
        desc = f"`{cmd}` (PID {pid}"
        if cwd:
            desc += f", Ordner `{cwd}`"
        desc += ")"
        parts.append(desc)
    if len(items) > 4:
        parts.append(f"+{len(items) - 4} weitere")
    return "; ".join(parts)


def _is_old_account_dead(
    detected_reason: str,
    stale: dict[str, Any],
    reg_block: dict[str, Any],
    quotas_snap: dict[str, Any] | None,
    adapter: AgyAdapter,
) -> bool:
    """Prüft, ob das alte Konto einer stale Pane sicher tot/erschöpft ist (überspringt 3-Min.-Gnadenfrist)."""
    if detected_reason in {"quota_reached", "auth_401"}:
        return True
    prev_slot = reg_block.get("previous_account")
    if not prev_slot or prev_slot == reg_block.get("active_account"):
        return False
    prev_epoch = reg_block.get("previous_switch_epoch")
    start_epoch = stale.get("start_epoch")
    if prev_epoch is not None and start_epoch is not None and float(start_epoch) < float(prev_epoch):
        return False  # Älter als der vorletzte Wechsel: Alt-Slot nicht eindeutig bestimmbar -> sicherheitshalber vorwarnen.
    if not isinstance(quotas_snap, dict):
        return False
    prov = (quotas_snap.get("providers") or {}).get(adapter.name)
    if not isinstance(prov, dict):
        return False
    accounts = prov.get("accounts") or []
    slot_entry = next((a for a in accounts if isinstance(a, dict) and a.get("id") == prev_slot), None)
    if slot_entry is None:
        return False
    if slot_entry.get("auth_state") != AUTH_OK:
        return True
    if prev_slot in _active_reactive_quarantined_slots(accounts, adapter.primary_lane):
        return True
    w_pct, h_pct = _active_lane_pcts(accounts, prev_slot, adapter.primary_lane)
    if (w_pct is not None and w_pct <= DRAIN_ZERO_THRESHOLD_PCT) or (
        h_pct is not None and h_pct <= DRAIN_ZERO_THRESHOLD_PCT
    ):
        return True
    return False


def statusline_active(screen: str) -> bool:
    """Bedingung 4a: Statuszeile am Fuß der Pane zeigt laufende Arbeit."""
    tail = [line for line in screen.splitlines() if line.strip()][-3:]
    return any(ACTIVE_STATUS_RE.search(line) for line in tail)


def statusline_active_turn(screen: str) -> bool:
    """Harte Aktivitätsanzeige eines laufenden Turns (`esc to interrupt` / `esc to cancel`)."""
    tail = [line for line in screen.splitlines() if line.strip()][-3:]
    return any(ACTIVE_TURN_RE.search(line) for line in tail)


def is_idle_timer_only_statusline(screen: str) -> bool:
    """Erkennt fail-closed reine Leerlauf-Timer (`? for shortcuts ... N task(s)` + nur Timer/Cron-Einträge)."""
    non_empty = [line for line in screen.splitlines() if line.strip()]
    tail = non_empty[-3:]
    if any(ACTIVE_TURN_RE.search(line) for line in tail):
        return False
    if not any(AGY_IDLE_SHORTCUTS_RE.search(line) and TASK_COUNT_RE.search(line) for line in tail):
        return False
    window = non_empty[-15:]
    if any(AGY_RUNNING_TOOL_RE.search(line) for line in window):
        return False
    entries: list[str] = []
    for line in window:
        match = AGY_TASK_ENTRY_RE.match(line)
        if match:
            entries.append(match.group(1).strip())
    if not entries:
        return False
    for payload in entries:
        cleaned = AGY_CRON_STEP_RE.sub("", payload)
        if any(ch in cleaned for ch in ("/", ";", "|", "&", "$", "`")):
            return False
        if not AGY_TIMER_ONLY_TASK_RE.search(payload):
            return False
    return True


def _load_anti_loop_state() -> dict[str, Any]:
    """Liest den Cooldown-Zustand über O_NOFOLLOW + O_NONBLOCK; ein fehlendes State-Verzeichnis ist leer."""
    path = state_dir() / ANTI_LOOP_STATE_FILE
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CliError(f"{ANTI_LOOP_STATE_FILE} ist keine reguläre Datei.", 3)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except CliError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CliError(f"{ANTI_LOOP_STATE_FILE} nicht lesbar: {exc}", 3) from exc
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if not isinstance(data, dict):
        raise CliError(f"{ANTI_LOOP_STATE_FILE} hat unerwartetes Format.", 3)
    return data


def _cooldown_in(data: dict[str, Any], pane_id: str, switch_epoch: float | None, now: float) -> float:
    entry = data.get(pane_id)
    if not isinstance(entry, dict):
        return 0.0
    try:
        last_ts = float(entry["ts"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CliError(f"{ANTI_LOOP_STATE_FILE}: Eintrag für {pane_id} unvollständig.", 3) from exc
    last_epoch = entry.get("switch_epoch")
    if switch_epoch is not None and last_epoch is not None and switch_epoch > last_epoch:
        return 0.0
    return max(0.0, ANTI_LOOP_COOLDOWN_S - (now - last_ts))


def anti_loop_cooldown(pane_id: str, switch_epoch: float | None, now: float | None = None) -> float:
    """Bedingung 6: Restzeit in Sekunden. 0 heißt erlaubt. Ohne bekannten switch_epoch-Stand gilt die Sperre."""
    current = time.time() if now is None else now
    return _cooldown_in(_load_anti_loop_state(), pane_id, switch_epoch, current)


def record_bounce_attempt(pane_id: str, switch_epoch: float | None, now: float | None = None) -> None:
    """Prüft den Cooldown und bucht den Versuch in einem Schritt unter demselben Lock, bevor /exit läuft.

    Zwei parallele Aufrufe können so nicht beide die Prüfung bestehen: der zweite sieht die Buchung des ersten.
    Ein Versuch innerhalb des Cooldowns wird abgelehnt und überschreibt den bestehenden Eintrag nicht.
    """
    root = ensure_state()
    current = time.time() if now is None else now
    fd = os.open(root / ANTI_LOOP_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load_anti_loop_state()
        remaining = _cooldown_in(data, pane_id, switch_epoch, current)
        if remaining > 0:
            raise CliError(f"Anti-Loop-Cap für {pane_id}: noch {round(remaining)} s Sperre, kein /exit.", 4)
        data[pane_id] = {"ts": current, "switch_epoch": switch_epoch}
        atomic_write(root / ANTI_LOOP_STATE_FILE,
                     (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), owner_only=True)
    finally:
        os.close(fd)


def _screen_sha256(screen: str) -> str:
    """Berechnet den SHA-256-Hash eines Pane-Screen-Strings für die Focus-Settle-Prüfung."""
    return hashlib.sha256(screen.encode("utf-8", errors="replace")).hexdigest()


def _is_focused_clean_idle(
    status: str | None,
    screen: str,
    label: str | None,
    active_descendants: list[dict[str, Any]],
    *,
    allow_idle_tasks: bool = False,
) -> bool:
    """Prüft, ob eine fokussierte Pane ruhig und entwurfsfrei ist (keine Unantastbarkeit nach Tab-Name)."""
    status_busy = statusline_active_turn(screen) if allow_idle_tasks else statusline_active(screen)
    return (
        status in READY_PANE_STATUSES
        and composer_draft(screen) is False
        and not status_busy
        and not active_descendants
        and label is not None
    )


def _focused_idle_settled(
    pane_id: str,
    switch_epoch: float | None,
    screen_sha256: str,
    *,
    is_clean_idle: bool,
    now: float | None = None,
    dry_run: bool = False,
) -> tuple[bool, float]:
    """Verfolgt die 30-s-Ruhefrist fokussierter Idle-Panes unter bounce-state.json['_focused_idle']."""
    current = time.time() if now is None else now
    if dry_run:
        if not is_clean_idle:
            return False, 0.0
        data = _load_anti_loop_state()
        focused_idle = data.get("_focused_idle")
        entry = focused_idle.get(pane_id) if isinstance(focused_idle, dict) else None
        if not isinstance(entry, dict):
            return False, 0.0
        first_seen = entry.get("first_seen")
        if (
            entry.get("screen_sha256") != screen_sha256
            or entry.get("switch_epoch") != switch_epoch
            or isinstance(first_seen, bool)
            or not isinstance(first_seen, (int, float))
            or not math.isfinite(first_seen)
            or current < float(first_seen)
        ):
            return False, 0.0
        elapsed = current - float(first_seen)
        return elapsed >= FOCUSED_IDLE_SETTLE_S, elapsed

    if not is_clean_idle and not (state_dir() / ANTI_LOOP_STATE_FILE).exists():
        return False, 0.0

    root = ensure_state()
    fd = os.open(root / ANTI_LOOP_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load_anti_loop_state()
        focused_idle = data.get("_focused_idle")
        if not isinstance(focused_idle, dict):
            focused_idle = {}
        if not is_clean_idle:
            if pane_id in focused_idle:
                del focused_idle[pane_id]
                if focused_idle:
                    data["_focused_idle"] = focused_idle
                else:
                    data.pop("_focused_idle", None)
                atomic_write(
                    root / ANTI_LOOP_STATE_FILE,
                    (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                    owner_only=True,
                )
            return False, 0.0
        entry = focused_idle.get(pane_id)
        first_seen = entry.get("first_seen") if isinstance(entry, dict) else None
        matches = (
            isinstance(entry, dict)
            and entry.get("screen_sha256") == screen_sha256
            and entry.get("switch_epoch") == switch_epoch
            and not isinstance(first_seen, bool)
            and isinstance(first_seen, (int, float))
            and math.isfinite(first_seen)
            and current >= float(first_seen)
        )
        if not matches:
            focused_idle[pane_id] = {
                "first_seen": current,
                "screen_sha256": screen_sha256,
                "switch_epoch": switch_epoch,
            }
            data["_focused_idle"] = focused_idle
            atomic_write(
                root / ANTI_LOOP_STATE_FILE,
                (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                owner_only=True,
            )
            return False, 0.0
        elapsed = current - float(first_seen)
        return elapsed >= FOCUSED_IDLE_SETTLE_S, elapsed
    finally:
        os.close(fd)


def _record_reactive_quarantine(
    slot_id: str | None,
    *,
    weekly_pct: int | float | None,
    five_hour_pct: int | float | None,
    weekly_reset: str | None = None,
    five_hour_reset: str | None = None,
    now: float | None = None,
) -> None:
    """Merkt einen reaktiv erschöpften Slot gegen Ping-Pong (bindet an die betroffene Achse bis zum Reset)."""
    if not slot_id:
        return
    current = time.time() if now is None else now
    root = ensure_state()
    fd = os.open(root / ANTI_LOOP_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load_anti_loop_state()
        q = data.get("_reactive_quarantine")
        if not isinstance(q, dict):
            q = {}
        # Alte Einträge ohne niedrige Achse (nur TTL) aufräumen; Achsen-Quarantänen überdauern bis zum Reset (max. 7 Tage).
        max_keep_s = 7 * DAY_S
        q = {
            sid: entry
            for sid, entry in q.items()
            if isinstance(entry, dict)
            and isinstance(entry.get("ts"), (int, float))
            and not isinstance(entry.get("ts"), bool)
            and 0 <= (current - float(entry["ts"])) < max_keep_s
        }
        q[slot_id] = {
            "ts": current,
            "weekly_pct": weekly_pct,
            "five_hour_pct": five_hour_pct,
            "weekly_reset": weekly_reset,
            "five_hour_reset": five_hour_reset,
        }
        data["_reactive_quarantine"] = q
        atomic_write(
            root / ANTI_LOOP_STATE_FILE,
            (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            owner_only=True,
        )
    finally:
        os.close(fd)


def _axis_recovered_after_quarantine(
    old_pct: int | float | None,
    cur_pct: int | float | None,
    old_reset: Any,
    cur_reset: Any,
) -> bool:
    """Prüft für eine bei Quarantäne-Eintrag niedrige Achse (<= 15 %), ob ein echter Reset/Anstieg erfolgte."""
    r_old = iso_to_epoch(old_reset)
    r_cur = iso_to_epoch(cur_reset)
    if r_old is not None and r_cur is not None and (r_cur - r_old) > 3600:
        return True
    if cur_pct is not None and cur_pct > LOW_QUOTA_LIVE_PROBE_PCT:
        if old_pct is None or cur_pct >= old_pct + 20:
            return True
    return False


def _active_reactive_quarantined_slots(
    accounts: list[dict[str, Any]],
    lane: str,
    now: float | None = None,
) -> set[str]:
    """Liefert Slots unter aktiver Reaktiv-Quarantäne.

    Bindet an die bei Eintragung niedrige Achse (<= 15 %): hebt erst auf, wenn diese Achse wirklich resettet
    oder > 15 % (+20 Punkte) gestiegen ist. Ohne niedrige Achse greift die TTL (1800 s).
    """
    current = time.time() if now is None else now
    try:
        data = _load_anti_loop_state()
    except CliError:
        return set()
    q = data.get("_reactive_quarantine")
    if not isinstance(q, dict) or not q:
        return set()
    by_id = {a.get("id"): a for a in accounts if isinstance(a, dict) and isinstance(a.get("id"), str)}
    quarantined: set[str] = set()
    for sid, entry in q.items():
        if not isinstance(sid, str) or not isinstance(entry, dict):
            continue
        ts = entry.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            continue
        if current < float(ts):
            continue
        old_w = _finite_pct(entry.get("weekly_pct"))
        old_h = _finite_pct(entry.get("five_hour_pct"))
        w_was_low = old_w is not None and old_w <= LOW_QUOTA_LIVE_PROBE_PCT
        h_was_low = old_h is not None and old_h <= LOW_QUOTA_LIVE_PROBE_PCT
        acc = by_id.get(sid)
        if acc is not None:
            lane_data = (acc.get("lanes") or {}).get(lane) or {}
            cur_w = _finite_pct(lane_data.get("weekly_pct"))
            cur_h = _effective_five_hour_pct(lane_data)
            cur_w_rst = lane_data.get("weekly_reset")
            cur_h_rst = lane_data.get("five_hour_reset")
            if w_was_low or h_was_low:
                w_ok = (not w_was_low) or _axis_recovered_after_quarantine(
                    old_w, cur_w, entry.get("weekly_reset"), cur_w_rst
                )
                h_ok = (not h_was_low) or _axis_recovered_after_quarantine(
                    old_h, cur_h, entry.get("five_hour_reset"), cur_h_rst
                )
                if w_ok and h_ok:
                    continue
                if (current - float(ts)) >= 7 * DAY_S:
                    continue
                quarantined.add(sid)
                continue
        # Keine Achse war <= 15 % (z. B. manuelles --reactive-exhausted): zeitliche TTL greift.
        if (current - float(ts)) < REACTIVE_QUARANTINE_TTL_S:
            quarantined.add(sid)
    return quarantined


HEAL_PREVIEWS_HEALTHY = frozenset({"would_sync_or_current", "would_recover_clobber"})


def token_expiry_blocker(adapter: AgyAdapter, now: float) -> str | None:
    """Optionales Ablaufdatum in der Token-JSON (`expires_at` oder `expiry`, Epoch oder ISO-UTC). Nur lesend."""
    try:
        data = json.loads((live_home() / adapter.token_rel).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("expires_at", data.get("expiry"))
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        expiry = float(raw)
    else:
        expiry = iso_to_epoch(raw)
    if expiry is None:
        return "disk_token_unhealthy:ablauf_unlesbar"
    return "disk_token_unhealthy:token_abgelaufen" if expiry <= now else None


def disk_token_blockers(adapter: AgyAdapter, now: float | None = None, reason: str = "switch_epoch") -> list[str]:
    """Bedingung 1: rein lesender Token-Vortest. Kein Refresh, keine Schreibzugriffe.

    Immer blockiert: unlesbares Live-Token, abgelaufenes oder unlesbares Ablaufdatum, quotas.json mit
    veraltetem Stand (> 300 s), unlesbarem Inhalt, fehlendem aktiven Slot oder auth_state ungleich ok.
    Bei reason auth_401 und quota_reached zusätzlich fail-closed: jeder heal_preview-Wert außer den gesunden
    Fällen (also no_live_token, no_active, unknown_active) und eine fehlende quotas.json.
    Bei switch_epoch bleibt ein fehlendes Live-Token kein Blocker, weil heal es als gültiges Ergebnis führt.
    """
    blockers: list[str] = []
    current = time.time() if now is None else now
    preview = heal_preview(adapter)
    strict = reason in {"auth_401", "quota_reached"}
    if preview == "unreadable":
        blockers.append("disk_token_unhealthy:unreadable")
    elif strict and preview not in HEAL_PREVIEWS_HEALTHY:
        blockers.append(f"disk_token_unhealthy:{preview}")
    if preview != "unreadable":
        expiry_blocker = token_expiry_blocker(adapter, current)
        if expiry_blocker:
            blockers.append(expiry_blocker)
    quota = state_dir() / QUOTA_SNAPSHOT_FILE
    if not quota.exists() and not quota.is_symlink():
        if strict:
            blockers.append("disk_token_unhealthy:quotas_fehlt")
        return blockers
    snap = _read_quotas_snapshot_safe(quota)
    if snap is None:
        return blockers + ["disk_token_unhealthy:quotas_unlesbar"]
    try:
        updated = float(snap["updated_epoch"])
        provider = snap["providers"][adapter.name]
    except (KeyError, TypeError, ValueError):
        return blockers + ["disk_token_unhealthy:quotas_unlesbar"]
    if not isinstance(provider, dict):
        return blockers + ["disk_token_unhealthy:quotas_unlesbar"]
    if current - updated > QUOTA_MAX_AGE_S:
        blockers.append("disk_token_unhealthy:quotas_veraltet")
    # Der Nachweis gilt nur für das Konto, das die Registry jetzt als aktiv führt. Ein Snapshot für ein anderes
    # Konto (oder eine ältere Wechselepoche) bestätigt den aktuellen Live-Stand nicht.
    reg_block = provider_block(load_registry(), adapter)
    if provider.get("active_account") != reg_block.get("active_account") or \
            provider.get("switch_epoch") != reg_block.get("switch_epoch"):
        blockers.append("disk_token_unhealthy:quotas_anderes_konto")
        return blockers
    accounts = provider.get("accounts")
    if not isinstance(accounts, list) or any(
        not isinstance(a, dict) or not isinstance(a.get("id"), str) for a in accounts
    ):
        return blockers + ["disk_token_unhealthy:quotas_unlesbar"]
    active = provider.get("active_account")
    account = next((a for a in accounts if a.get("id") == active), None)
    if account is None:
        blockers.append("disk_token_unhealthy:aktiver_slot_fehlt")
    else:
        lanes = account.get("lanes")
        if not isinstance(lanes, dict) or not isinstance(lanes.get(adapter.primary_lane), dict):
            return blockers + ["disk_token_unhealthy:quotas_unlesbar"]
        if account.get("auth_state") != AUTH_OK:
            blockers.append(f"disk_token_unhealthy:auth_{account.get('auth_state')}")
    return blockers


def conversation_collision(root: Path, conversation: str | None, pid: int) -> bool:
    """Bedingung 5: eine zweite lebende agy-PID trägt dieselbe Konversation."""
    if not conversation:
        return False
    return any(r["conversation_id"] == conversation and r["pid"] != pid for r in scan_agy_processes(root))


def auth_401_evidence(screen: str) -> bool:
    tail = [line for line in screen.splitlines() if line.strip()][-15:]
    return any(AUTH_401_RE.search(line) for line in tail)


def primary_quota_reached_evidence(screen: str) -> bool:
    """Prüft die letzten 20 nicht-leeren Zeilen auf primäre AGY-Kontosperren (ohne Third-Party-Lane)."""
    tail = [line for line in screen.splitlines() if line.strip()][-20:]
    return any(PRIMARY_QUOTA_REACHED_RE.search(line) for line in tail)


def quota_reached_evidence(screen: str) -> bool:
    """Prüft die letzten 20 nicht-leeren Zeilen auf AGY-Quota-Sperren (Individual, Third-Party, Model)."""
    tail = [line for line in screen.splitlines() if line.strip()][-20:]
    return any(QUOTA_REACHED_RE.search(line) for line in tail)


def briefkasten_unread(pane_id: str) -> int | None:
    """Anzahl ungelesener Nachrichten (oberste Ebene des Pane-Briefkastens, ohne gelesen/)."""
    base = Path(os.environ.get("HERDR_BRIEFKASTEN_DIR") or BRIEFKASTEN_DEFAULT).expanduser()
    folder = base / pane_id.replace(":", "_")
    try:
        return sum(1 for f in folder.glob("*.md") if f.is_file())
    except OSError:
        return None


def _load_rollen_registry_safe(rollen_path: Path | None = None) -> dict[str, Any]:
    """Liest rollen.json; bei fehlender, verlinkter, unlesbarer oder nicht-objektförmiger Datei liefert das `{}`."""
    path = Path(rollen_path or os.environ.get("HERDR_ROLLEN_PATH") or ROLLEN_JSON_DEFAULT).expanduser()
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse_iso_epoch(value: Any) -> float | None:
    """ISO-8601-Zeitstempel als Epoche; alles Unlesbare liefert None."""
    from datetime import datetime, timezone

    if isinstance(value, bool) or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _is_superseded_pane(
    pane_id: str,
    label: str | None = None,
    *,
    rollen_data: dict[str, Any] | None = None,
    now: float | None = None,
) -> bool:
    """True für eine abgelöste Alt-Pane: `[abgelöst]`-Tab oder gültiger pane_redirects-Eintrag (inkl. Rollback-Schutz).

    Fail-safe: Ohne belastbares Label und ohne lesbares Redirect-Ziel ist eine Pane nie abgelöst.
    """
    if isinstance(label, str) and label.strip().lower().startswith(SUPERSEDED_LABEL_PREFIX):
        return True
    data = rollen_data if isinstance(rollen_data, dict) else _load_rollen_registry_safe()
    redirects = data.get("pane_redirects")
    entry = redirects.get(pane_id) if isinstance(redirects, dict) else None
    if not isinstance(entry, dict):
        return False
    to_pane = str(entry.get("to_pane_id") or "").strip()
    if not to_pane or to_pane == pane_id:
        return False
    eff_now = time.time() if now is None else now
    bis_ts = _parse_iso_epoch(entry.get("bis"))
    if bis_ts is not None and (eff_now - bis_ts) > SUPERSEDED_REDIRECT_TTL_S:
        return False
    # Rollback-Schutz: Die Pane läuft wieder als aktive Rolle.
    rollen = data.get("rollen")
    for role_info in (rollen.values() if isinstance(rollen, dict) else rollen if isinstance(rollen, list) else ()):
        if isinstance(role_info, dict) and role_info.get("pane_id") == pane_id:
            return False
    return True


def guard_blockers(
    adapter: AgyAdapter,
    pane: dict[str, Any],
    *,
    root: Path,
    pid: int,
    conversation: str | None,
    label: str | None,
    screen: str,
    switch_epoch: float | None,
    reason: str,
    allow_focused: bool,
    source: str | None,
    allow_daemon_bounce: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Gemeinsame Vorbedingungen für Dry-Run, --yes und Frischprüfung vor /exit (ohne Namens-Unantastbarkeit)."""
    blockers: list[str] = []
    # None heißt: Tab-Beschriftung nicht lesbar (fail-closed: Tab-Zustand unbekannt).
    if label is None:
        blockers.append("tab_schutz_unbekannt")
    # Ablöste Alt-Panes werden weder direkt noch vor /exit angefasst: Weckruf und Drain würden bei Nachfolgern landen.
    if _is_superseded_pane(str(pane.get("pane_id") or ""), label):
        blockers.append("superseded_pane")
    if reason in {"auth_401", "quota_reached"} and not source:
        blockers.append("zielbindung_quelle_fehlt")
    if reason == "auth_401" and not auth_401_evidence(screen):
        blockers.append("auth_401_nicht_belegt")
    if reason == "quota_reached" and not quota_reached_evidence(screen):
        blockers.append("quota_reached_nicht_belegt")
    blockers += focus_blockers(pane, allow_focused)
    if conversation_collision(root, conversation, pid):
        blockers.append("conversation_uuid_collision")
    cooldown = anti_loop_cooldown(pane.get("pane_id", ""), switch_epoch)
    if cooldown > 0:
        blockers.append("anti_loop_cap_active")
    tok_blockers = disk_token_blockers(adapter, reason=reason)
    blockers += tok_blockers

    descendants = find_active_descendants(root, pid)
    daemon_policy = _load_daemon_policy()
    if daemon_policy is not None:
        desc_classification = daemon_policy.classify_descendants(
            root,
            descendants,
            is_protected_fn=_is_protected_descendant,
        )
    else:
        desc_classification = {
            "classification": "active_work" if descendants else "none",
            "is_pure_idle_listener_daemon": False,
            "total_count": len(descendants),
            "idle_listener_count": 0,
            "active_work_count": len(descendants),
            "items": [],
            "reasons": ["daemon_policy_unavailable"] if descendants else [],
        }
    active_turn = statusline_active_turn(screen)
    daemon_approved = False
    if descendants and allow_daemon_bounce and daemon_policy is not None:
        elig = daemon_policy.evaluate_daemon_bounce_eligibility(
            reason=reason,
            pane_status=pane.get("agent_status"),
            ready_statuses=READY_PANE_STATUSES,
            composer_draft_state=composer_draft(screen),
            statusline_active_turn_flag=active_turn,
            descendants_classification=desc_classification,
            healthy_target_available=not tok_blockers,
            allow_daemon_bounce=True,
            other_blockers=blockers,
        )
        daemon_approved = bool(elig["allowed"])
    if descendants and not daemon_approved:
        blockers.append("active_or_hung_descendant")
    timer_only_idle = False
    if statusline_active(screen):
        if active_turn:
            blockers.append("active_statusline")
        elif reason in {"quota_reached", "auth_401"} and not descendants:
            # Auf totem/erschöpftem Konto laufen In-Process-Timer nur weiter gegen HTTP 429/401.
            timer_only_idle = True
        elif reason == "switch_epoch" and not descendants and is_idle_timer_only_statusline(screen):
            # Reiner Leerlauf-Timer (z. B. AGY schedule) ohne Kindprozesse: darf mit Weckruf neu starten.
            timer_only_idle = True
        elif not daemon_approved:
            blockers.append("active_statusline")
    return blockers, {
        "active_descendants": descendants,
        "descendant_classification": desc_classification,
        "daemon_bounce_approved": daemon_approved,
        "cooldown_remaining_s": round(cooldown, 1),
        "timer_only_idle": timer_only_idle,
        "statusline_active_turn": active_turn,
    }


def live_blockers(status: str | None, draft: bool | None) -> list[str]:
    """Gemeinsame Live-Vorbedingungen für --dry-run und --yes: dieselbe Prüfung an beiden Stellen."""
    blockers: list[str] = []
    if status not in READY_PANE_STATUSES:
        blockers.append(f"Pane nicht bereit (agent_status {status!r}; erlaubt: {', '.join(sorted(READY_PANE_STATUSES))})")
    if draft is not False:
        blockers.append("Composer enthält Entwurf oder ist nicht eindeutig erkennbar")
    return blockers


def _is_idle_composer_placeholder(text: str) -> bool:
    """Erkennt bekannte Leerlauf-Platzhalter von AGY/Claude/Codex (inkl. gekürzter Modus-Hinweise)."""
    cleaned = text.strip()
    if not cleaned:
        return True
    if AGY_UNSUBMITTED_ATTACHMENT_RE.search(cleaned):
        return False
    lowered = cleaned.lower()
    if lowered in COMPOSER_EXACT_IDLE_HINTS:
        return True
    m = AGY_TRUNCATED_TAIL_RE.match(lowered)
    if m:
        stem = m.group(1)
        if len(stem) >= 12 and any(
            len(stem) < len(hint) and stem == hint[: len(stem)] for hint in AGY_MODE_IDLE_HINTS
        ):
            return True
    return False


def composer_draft(screen: str) -> bool | None:
    """True: Entwurfstext im Composer. False: Composer leer. None: Composer nicht eindeutig erkennbar."""
    lines = screen.splitlines()
    found: str | None = None
    for i in range(len(lines) - 2):
        if lines[i].strip().startswith("─") and lines[i + 2].strip().startswith("─"):
            prompt = lines[i + 1].lstrip()
            if prompt and prompt[0] in (">", "›", "❯"):
                found = prompt[1:].strip()
    if found is None:
        return None
    return not _is_idle_composer_placeholder(found)


def conversation_sizes(conversation_id: str) -> tuple[int, int]:
    """(db_bytes, brain_bytes). Die Schwelle gilt nur für db_bytes; brain_bytes ist informativ."""
    base = live_home() / ".gemini/antigravity-cli"
    db_bytes = sum(f.stat().st_size for f in (base / "conversations").glob(f"{conversation_id}.*") if f.is_file())
    brain = base / "brain" / conversation_id
    brain_bytes = sum(f.stat().st_size for f in brain.rglob("*") if f.is_file()) if brain.is_dir() else 0
    return db_bytes, brain_bytes


def heal_preview(adapter: AgyAdapter) -> str:
    """Read-only Vorschau dessen, was heal täte. Schreibt nichts."""
    live_token = live_home() / adapter.token_rel
    if not live_token.exists():
        return "no_live_token"
    live_email = read_id_email(live_token)
    if live_email is None:
        return "unreadable"
    block = provider_block(load_registry(), adapter)
    active_id = block.get("active_account")
    if not active_id:
        return "no_active"
    active = find_slot(block, active_id)
    if active is None:
        return "unknown_active"
    return "would_sync_or_current" if live_email == active.get("email") else "would_recover_clobber"


def plan_bounce(
    adapter: AgyAdapter,
    pane_id: str,
    herdr: Any,
    *,
    conversation: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    force_pane: bool = False,
    proc: Path | None = None,
    reason: str = "switch_epoch",
    allow_focused: bool = False,
    expected_focused_screen_sha256: str | None = None,
    source: str | None = None,
    replay_msg_ids: list[str] | None = None,
    allow_default_model: bool = False,
    allow_large_db: bool = False,
    allow_daemon_bounce: bool = False,
    role_maps: tuple[dict[str, str], dict[str, str], tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    if reason not in BOUNCE_REASONS:
        raise CliError(f"Unbekannter --reason {reason!r}; erlaubt: {', '.join(BOUNCE_REASONS)}.", 2)
    replay_ids = list(replay_msg_ids or [])
    if any(REPLAY_ID_RE.fullmatch(i) is None for i in replay_ids):
        raise CliError("--replay-msg-id enthält unzulässige Zeichen.", 2)
    pane = next((p for p in herdr.pane_list() if p.get("pane_id") == pane_id), None)
    if pane is None:
        raise CliError(f"Pane {pane_id} existiert nicht.", 4)
    if pane.get("agent") != adapter.name:
        raise CliError(f"Pane {pane_id} läuft nicht mit {adapter.name} (agent={pane.get('agent')!r}).", 4)
    switch_epoch = provider_block(load_registry(), adapter).get("switch_epoch")
    root = proc or proc_root()
    records = [r for r in scan_agy_processes(root) if r["pane_id"] == pane_id]
    if len(records) != 1:
        raise CliError(f"Pane {pane_id}: {len(records)} agy-Prozesse laut /proc, genau einer erwartet.", 4)
    rec = records[0]
    stale = switch_epoch is not None and rec["start_epoch"] < switch_epoch
    # Der 401-Grund betrifft einen laufenden Prozess mit totem Token, daher ist Veraltung dort nicht Voraussetzung.
    if not stale and not force_pane and reason != "auth_401":
        raise CliError("Prozess ist nicht veraltet; --force-pane nur bei bewusst gesetztem Ausnahmefall.", 4)

    pane_session = (pane.get("agent_session") or {}).get("value")
    proc_conv = rec["conversation_id"]
    if conversation and proc_conv and conversation != proc_conv:
        raise CliError("--conversation weicht von der Konversation des Prozesses ab.", 4)
    conv = conversation or proc_conv or pane_session
    work_dir = cwd or rec["cwd"]
    use_model = model or rec["model"]
    default_model_mode = allow_default_model and model is None and rec["model"] is None

    blockers: list[str] = []
    conv_ok = bool(conv) and CONVERSATION_UUID_RE.fullmatch(conv or "") is not None
    if not conv_ok:
        blockers.append("conversation_id nicht ermittelbar")
    elif pane_session and pane_session != conv:
        blockers.append("Pane-Session und Konversation weichen voneinander ab")
    if not work_dir:
        blockers.append("cwd nicht ermittelbar")
    elif not os.path.isdir(work_dir):
        # Ein fehlendes Verzeichnis lässt den Neustart nach /exit scheitern, die alte Sitzung wäre dann beendet.
        blockers.append("cwd_ungueltig")
    if not use_model:
        if not default_model_mode:
            blockers.append("Modell nicht ermittelbar")
    elif not MODEL_RE.fullmatch(use_model):
        blockers.append("Modell enthält unzulässige Zeichen")
    db_bytes, brain_bytes = conversation_sizes(conv) if conv_ok else (0, 0)
    if db_bytes > BOUNCE_MAX_BYTES and (not allow_large_db or db_bytes > BOUNCE_HARD_MAX_BYTES):
        if db_bytes > BOUNCE_HARD_MAX_BYTES:
            blockers.append(f"Konversations-DB {db_bytes} Byte über harter Schwelle {BOUNCE_HARD_MAX_BYTES}")
        else:
            blockers.append(f"Konversations-DB {db_bytes} Byte über Schwelle {BOUNCE_MAX_BYTES}")

    tab_id = pane.get("tab_id") or rec["tab_id"]
    label = herdr.tab_label(tab_id) if tab_id else None
    role_stem, role_profile = resolve_role_profile(label, role_maps=role_maps)
    screen = herdr.screen_text(pane_id)
    screen_sha256 = _screen_sha256(screen)
    draft = composer_draft(screen)
    blockers_live = live_blockers(pane.get("agent_status"), draft)
    guard, details = guard_blockers(
        adapter, pane, root=root, pid=rec["pid"], conversation=conv if conv_ok else None, label=label,
        screen=screen, switch_epoch=switch_epoch, reason=reason, allow_focused=allow_focused, source=source,
        allow_daemon_bounce=allow_daemon_bounce,
    )
    blockers += guard
    if (
        pane.get("focused") is True
        and allow_focused
        and expected_focused_screen_sha256
        and screen_sha256 != expected_focused_screen_sha256
    ):
        blockers.append("focused_screen_changed")

    # Live-Blocker bleiben separat ausgewiesen; execute_bounce prüft sie unmittelbar vor /exit erneut.
    resumable = not blockers
    resume_cmd = (
        (["agy", "--conversation", conv] if default_model_mode else ["agy", "--conversation", conv, "--model", use_model])
        if resumable
        else None
    )
    return {
        "dry_run": False,
        "provider": adapter.name,
        "pane_id": pane_id,
        "tab_id": tab_id,
        "tab_label": label,
        "role_stem": role_stem,
        "role_profile": role_profile,
        "reason": reason,
        "source": source,
        "allow_focused": allow_focused,
        "expected_focused_screen_sha256": expected_focused_screen_sha256,
        "screen_sha256": screen_sha256,
        "allow_default_model": allow_default_model,
        "allow_large_db": allow_large_db,
        "allow_daemon_bounce": allow_daemon_bounce,
        "replay_msg_ids": replay_ids,
        "focused": pane.get("focused"),
        "active_descendants": details["active_descendants"],
        "daemon_classification": details["descendant_classification"],
        "daemon_bounce_approved": bool(details["daemon_bounce_approved"]),
        "daemon_descendants": details["active_descendants"] if details["daemon_bounce_approved"] else [],
        "cooldown_remaining_s": details["cooldown_remaining_s"],
        "timer_only_bounce": bool(details.get("timer_only_idle")),
        "pane_status": pane.get("agent_status"),
        "pid": rec["pid"],
        "start_epoch": rec["start_epoch"],
        "switch_epoch": switch_epoch,
        "stale": stale,
        "force_pane": force_pane,
        "conversation_id": conv if conv_ok else None,
        "cwd": work_dir,
        "model": use_model,
        "db_bytes": db_bytes,
        "brain_bytes": brain_bytes,
        "limit_bytes": BOUNCE_MAX_BYTES,
        "hard_limit_bytes": BOUNCE_HARD_MAX_BYTES,
        "large_db_warning": bool(db_bytes > BOUNCE_MAX_BYTES),
        "composer_draft": draft,
        "statusline_active_turn": bool(details["statusline_active_turn"]),
        "live_blockers": blockers_live,
        "heal_preview": heal_preview(adapter),
        "action": "in_place_resume" if resumable else None,
        "resume_cmd": resume_cmd,
        "recommended_action": "in_place_resume" if resumable else "herdr-mutter-kind",
        "to_model": use_model,
        "blockers": blockers,
    }


def execute_bounce(adapter: AgyAdapter, plan: dict[str, Any], herdr: Any, *, proc: Path | None = None,
                   exit_timeout_s: float = BOUNCE_EXIT_TIMEOUT_S,
                   start_timeout_s: float = BOUNCE_START_TIMEOUT_S,
                   shell_timeout_s: float = BOUNCE_SHELL_TIMEOUT_S, poll_s: float = 0.5,
                   resume_prompt: bool = True,
                   ready_timeout_s: float = WAKEUP_READY_TIMEOUT_S,
                   work_timeout_s: float = WAKEUP_WORK_TIMEOUT_S,
                   quiet_recheck_s: float = 0.0,
                   wakeup_text: str | None = None) -> dict[str, Any]:
    if plan["recommended_action"] != "in_place_resume":
        return {**plan, "status": "refused", "recommended_action": "herdr-mutter-kind",
                "wakeup_sent": False, "wakeup_status": "not_attempted"}
    pane_id = plan["pane_id"]
    root = proc or proc_root()
    # Frische Prüfung unmittelbar vor /exit mit derselben Funktion wie der Dry-Run.
    fresh = _fresh_blockers(adapter, plan, herdr, root)
    if fresh:
        raise CliError("Live-Vorbedingung verletzt, fail-closed, kein /exit: " + "; ".join(fresh), 4)
    # Bedingung 4c: außer beim eindeutigen 401- oder quota_reached-Beleg ohne Daemon-Bounce muss die Pane über zwei Messungen ruhen.
    if plan["reason"] not in {"auth_401", "quota_reached"} or plan.get("daemon_bounce_approved"):
        first = _quiet_snapshot(herdr, pane_id, root, plan["pid"])
        if quiet_recheck_s > 0:
            time.sleep(quiet_recheck_s)
        second = _quiet_snapshot(herdr, pane_id, root, plan["pid"])
        if plan.get("daemon_bounce_approved"):
            daemon_policy = _load_daemon_policy()
            if daemon_policy is None:
                raise CliError("Daemon-Policy-Modul nicht verfügbar; Daemon-Bounce fail-closed gesperrt.", 4)
            if first[0] != second[0]:
                raise CliError("Ruhenachweis nicht bestanden (Pane-Ausgabe geändert), kein /exit.", 4)
            if second[1]:
                prev_map = {(int(r["pid"]), r.get("start_ticks")): r for r in first[1]}
                recheck = daemon_policy.classify_descendants(
                    root, second[1], prev_by_key=prev_map, is_protected_fn=_is_protected_descendant
                )
                if not recheck["is_pure_idle_listener_daemon"]:
                    raise CliError("Ruhenachweis nicht bestanden (Nachfahren kein reiner idle_listener_daemon).", 4)
        elif first != second or first[1] or second[1]:
            raise CliError("Ruhenachweis nicht bestanden (Pane-Ausgabe geändert oder Nachfahren aktiv), kein /exit.", 4)
    with switch_lock():
        heal_result = heal_locked(adapter)
    if heal_result == "unreadable":
        raise CliError("Live-Token nicht lesbar; Bounce abgebrochen.", 3)

    # Nach Ruhephase und Heal erneut prüfen: Fokus, Tab-Schutz und Prozessbindung können sich inzwischen geändert haben.
    late = _fresh_blockers(adapter, plan, herdr, root)
    if late:
        raise CliError("Live-Vorbedingung nach der Ruhephase verletzt, fail-closed, kein /exit: " + "; ".join(late), 4)

    daemon_stopped_snapshot: list[dict[str, Any]] = []
    if plan.get("daemon_bounce_approved"):
        daemon_policy = _load_daemon_policy()
        if daemon_policy is None:
            raise CliError("Daemon-Policy-Modul nicht verfügbar; Daemon-Bounce fail-closed gesperrt.", 4)
        live_desc = find_active_descendants(root, plan["pid"])
        if live_desc:
            quiescent, q_reason = _check_descendants_quiescent(
                root, plan["pid"], live_desc, sample_s=quiet_recheck_s if quiet_recheck_s > 0 else 0.0
            )
            if not quiescent:
                raise CliError(f"Daemon-Ruheprüfung vor Stopp fehlgeschlagen: {q_reason}", 4)
            live_after = find_active_descendants(root, plan["pid"])
            prev_map = {(int(r["pid"]), r.get("start_ticks")): r for r in live_desc}
            daemon_cls = daemon_policy.classify_descendants(
                root, live_after, prev_by_key=prev_map if live_after else None, is_protected_fn=_is_protected_descendant
            )
            if live_after and not daemon_cls["is_pure_idle_listener_daemon"]:
                raise CliError("Nachfahren vor Daemon-Stopp nicht mehr rein idle_listener_daemon.", 4)
            cleared, daemon_stopped_snapshot = _terminate_descendants_safely(
                root, plan["pid"], verified_descendants=live_after or live_desc
            )
            if not cleared:
                raise CliError("Daemon-Nachfahren konnten nicht sicher beendet werden; kein /exit.", 4)
            settled, settle_reason = _wait_statusline_settle_after_kill(herdr, pane_id)
            if not settled:
                raise CliError(f"Statuszeile nach Daemon-Stopp nicht beruhigt ({settle_reason}); kein /exit.", 4)
            if find_active_descendants(root, plan["pid"]):
                raise CliError("Nach Daemon-Stopp leben noch Nachfahren; fail-closed, kein /exit.", 4)
            post_kill_fresh = _fresh_blockers(adapter, plan, herdr, root)
            if post_kill_fresh:
                raise CliError(
                    "Live-Vorbedingung nach Daemon-Stopp verletzt, fail-closed, kein /exit: "
                    + "; ".join(post_kill_fresh),
                    4,
                )

    # Versuch vor /exit persistieren, damit auch ein gescheiterter Versuch den Anti-Loop-Cap auslöst.
    # record_bounce_attempt prüft den Cooldown unter demselben Lock und lehnt einen zweiten Versuch ab.
    record_bounce_attempt(pane_id, plan["switch_epoch"])
    result = _bounce_steps(herdr, root, plan, heal_result, exit_timeout_s, start_timeout_s, shell_timeout_s, poll_s)
    result.update({"wakeup_sent": False, "wakeup_status": "not_attempted", "reason": plan["reason"],
                   "source": plan["source"], "unread_count": briefkasten_unread(pane_id)})
    if daemon_stopped_snapshot:
        result["drained_processes"] = len(daemon_stopped_snapshot)
    if result["status"] == "ok":
        if resume_prompt:
            if daemon_stopped_snapshot and wakeup_text is None:
                wakeup_text = (
                    "Kontowechsel abgeschlossen. "
                    "Folgende Hintergrundprozesse wurden dafür sauber beendet: "
                    f"{_format_descendant_summary(daemon_stopped_snapshot)}. "
                    "Bitte starte sie neu, falls sie noch gebraucht werden."
                )
            timer_msg = (
                WAKEUP_TIMER_TEXT
                if plan.get("timer_only_bounce") and plan["reason"] == "switch_epoch"
                else None
            )
            if wakeup_text and timer_msg:
                wakeup_msg: str | None = f"{wakeup_text} {timer_msg}"
            else:
                wakeup_msg = wakeup_text or timer_msg
            # Kontowechsel-Bounces wecken dringend; reine Leerlauf-Timer-Bounces bleiben im normalen Takt.
            result.update(_wakeup(herdr, pane_id, ready_timeout_s, work_timeout_s, poll_s,
                                  replay_msg_ids=plan["replay_msg_ids"], cwd=plan.get("cwd"),
                                  wakeup_text=wakeup_msg,
                                  ring_class="dringend" if plan["reason"] in {"quota_reached", "auth_401"} else "normal"))
        else:
            result.update({"wakeup_sent": False, "wakeup_status": "disabled"})
    log_event(
        "pane_bounced",
        provider=adapter.name,
        pane_id=pane_id,
        conversation_id=plan["conversation_id"],
        old_pid=plan["pid"],
        new_pid=result.get("new_pid"),
        status=result["status"],
        stage=result.get("stage"),
        reason=plan["reason"],
        source=plan["source"],
        wakeup_sent=result["wakeup_sent"],
        wakeup_status=result["wakeup_status"],
    )
    return result


def _fresh_blockers(adapter: AgyAdapter, plan: dict[str, Any], herdr: Any, root: Path) -> list[str]:
    """Frischprüfung unmittelbar vor /exit: Pane, Tab-Schutz, Prozessbindung und Arbeitsverzeichnis neu lesen."""
    pane = next((p for p in herdr.pane_list() if p.get("pane_id") == plan["pane_id"]), None)
    if pane is None:
        return ["Pane verschwunden"]
    screen = herdr.screen_text(plan["pane_id"])
    blockers = live_blockers(pane.get("agent_status"), composer_draft(screen))
    # Die Tab-Beschriftung wird erneut gelesen: ein im Plan ungeschützter Tab kann inzwischen umbenannt sein.
    fresh_label = herdr.tab_label(plan["tab_id"]) if plan.get("tab_id") else None
    guard, _details = guard_blockers(
        adapter, pane, root=root, pid=plan["pid"], conversation=plan["conversation_id"], label=fresh_label,
        screen=screen, switch_epoch=plan["switch_epoch"], reason=plan["reason"],
        allow_focused=plan["allow_focused"], source=plan["source"],
        allow_daemon_bounce=bool(plan.get("allow_daemon_bounce", False)),
    )
    blockers += guard
    expected_sha = plan.get("expected_focused_screen_sha256")
    if pane.get("focused") is True and plan.get("allow_focused") and expected_sha:
        fresh_sha = _screen_sha256(screen)
        if fresh_sha != expected_sha:
            fresh_clean_idle = _is_focused_clean_idle(
                pane.get("agent_status"),
                screen,
                fresh_label,
                _details["active_descendants"],
            )
            _focused_idle_settled(
                plan["pane_id"],
                plan["switch_epoch"],
                fresh_sha if fresh_clean_idle else "",
                is_clean_idle=fresh_clean_idle,
                dry_run=False,
            )
            blockers.append("focused_screen_changed")
    planned_model = plan.get("model")
    allow_default_model = bool(plan.get("allow_default_model", False))
    if not planned_model:
        if not allow_default_model:
            blockers.append("Modell nicht ermittelbar")
    elif not MODEL_RE.fullmatch(str(planned_model)):
        blockers.append("Modell enthält unzulässige Zeichen")
    allow_large_db = bool(plan.get("allow_large_db", False))
    if plan.get("conversation_id"):
        db_bytes, _ = conversation_sizes(plan["conversation_id"])
        if db_bytes > BOUNCE_MAX_BYTES and (not allow_large_db or db_bytes > BOUNCE_HARD_MAX_BYTES):
            if db_bytes > BOUNCE_HARD_MAX_BYTES:
                blockers.append(f"Konversations-DB {db_bytes} Byte über harter Schwelle {BOUNCE_HARD_MAX_BYTES}")
            else:
                blockers.append(f"Konversations-DB {db_bytes} Byte über Schwelle {BOUNCE_MAX_BYTES}")
    # Derselbe Prozess mit derselben Startzeit und Konversation muss noch allein auf dieser Pane laufen.
    on_pane = [r for r in scan_agy_processes(root) if r["pane_id"] == plan["pane_id"]]
    if len(on_pane) != 1 or (on_pane[0]["pid"], on_pane[0]["start_epoch"]) != (plan["pid"], plan["start_epoch"]):
        blockers.append("prozessbindung_geaendert")
    else:
        # Dieselben Quellen wie der Planer: ein ausdrücklich gesetztes Prozess-Argument und die Pane-Session
        # müssen zur geplanten Konversation passen. Fehlt beides, war die Konversation nie bestimmt.
        planned = plan["conversation_id"]
        pane_session = (pane.get("agent_session") or {}).get("value")
        process_conversation = on_pane[0]["conversation_id"]
        if not planned or (process_conversation and process_conversation != planned) or \
                (pane_session and pane_session != planned):
            blockers.append("konversation_geaendert")
    if not plan.get("cwd") or not os.path.isdir(plan["cwd"]):
        blockers.append("cwd_ungueltig")
    return blockers


def _quiet_snapshot(herdr: Any, pane_id: str, root: Path, pid: int) -> tuple[str, list[dict[str, Any]]]:
    return herdr.screen_text(pane_id), find_active_descendants(root, pid)


def _pane_status(herdr: Any, pane_id: str) -> str | None:
    return next((p.get("agent_status") for p in herdr.pane_list() if p.get("pane_id") == pane_id), None)


def _wakeup_safe_cwd(preferred_cwd: str | None) -> str:
    """Liefert ein gültiges Arbeitsverzeichnis ungleich $HOME (verhindert FORBIDDEN_HOME_CWD unter systemd)."""
    try:
        home_real = Path.home().resolve()
    except OSError:
        home_real = Path("/home/simon")
    candidates: list[Path] = []
    if preferred_cwd:
        candidates.append(Path(preferred_cwd))
    candidates.append(Path(__file__).resolve().parent.parent)
    candidates.append(Path(tempfile.gettempdir()))
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_dir() and resolved != home_real:
                return str(resolved)
        except OSError:
            continue
    return "/tmp"


def _wakeup_clean_env() -> dict[str, str]:
    """Entfernt eigene Pane-Variablen, damit herdr_chat.py nicht die fokussierte Pane als Absender übernimmt."""
    env = dict(os.environ)
    for key in ("HERDR_PANE_ID", "HERDR_TAB_ID", "HERDR_WORKSPACE_ID"):
        env.pop(key, None)
    return env


def _send_herdr_message(
    target: str,
    text: str,
    *,
    betreff: str,
    cwd: str | None = None,
    no_ring: bool = True,
    timeout_s: float = 15.0,
    direkt: bool = False,
    ring_class: str | None = None,
) -> tuple[bool, str]:
    """Dünner, non-blocking herdr_chat.py send --durable-Helper ohne READY_PANE_STATUSES-/working_seen-Poller.

    `direkt` umgeht pane_redirects und gehört an physische pane_id-Ziele; Aliasziele wie `nr1` behalten die Umleitung.
    """
    safe_cwd = _wakeup_safe_cwd(cwd)
    chat_bin = os.environ.get("HERDR_CHAT_BIN") or HERDR_CHAT_DEFAULT
    argv = ([sys.executable] if chat_bin.endswith(".py") else []) + [
        chat_bin,
        "send",
        "--durable",
        "--art",
        "nachricht",
        "--betreff",
        betreff,
        "--ignore-limit-guard",
        "--sender-label",
        WAKEUP_SENDER_LABEL,
        "--worktree",
        safe_cwd,
    ]
    if no_ring:
        argv.append("--no-ring")
    if direkt:
        argv.append("--direkt")
    if ring_class:
        argv.extend(["--ring-class", str(ring_class)])
    argv.extend([target, text])
    try:
        sent = subprocess.run(
            argv,
            cwd=safe_cwd,
            env=_wakeup_clean_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"send_failed: {exc}"
    if sent.returncode != 0:
        err_line = next((ln.strip() for ln in (sent.stderr or "").splitlines() if ln.strip()), "")
        detail = f" ({err_line[:120]})" if err_line else ""
        return False, f"send_failed: exit {sent.returncode}{detail}"
    return True, "sent"


def _wakeup(herdr: Any, pane_id: str, ready_timeout_s: float, work_timeout_s: float, poll_s: float,
            replay_msg_ids: list[str] | None = None, *, cwd: str | None = None,
            wakeup_text: str | None = None, ring_class: str = "normal") -> dict[str, Any]:
    """Weckruf nach dem Kontowechsel: erst auf idle warten, Banner wegdrücken, dann über herdr_chat senden.

    `--direkt` und eine explizite `--ring-class` gehören zu jedem Weckruf: Die Pane ist frisch gestartet und physisch
    bekannt, und ohne Klingelklasse landet die Nachricht bei aktivem stage_c_ring im Digest statt im Vordergrund.
    """
    # Ein Fehler beim Beobachten ist getrennt vom Versand zu melden. Der Neustart ist zu diesem Zeitpunkt bereits
    # abgeschlossen, deshalb darf eine herdr-Störung hier nicht als gescheiterter Bounce erscheinen.
    sent_ok = False
    try:
        deadline = time.monotonic() + ready_timeout_s
        while _pane_status(herdr, pane_id) not in READY_PANE_STATUSES:
            if time.monotonic() > deadline:
                return {"wakeup_sent": False, "wakeup_status": "pane_not_ready"}
            time.sleep(poll_s)
        if WAKEUP_BANNER in herdr.screen_text(pane_id):
            herdr.send_keys(pane_id, "esc")
            time.sleep(poll_s)

        text = wakeup_text or WAKEUP_TEXT
        if replay_msg_ids:
            text += " Abgebrochene Nachricht: " + ", ".join(replay_msg_ids) + "."
        safe_cwd = _wakeup_safe_cwd(cwd)
        chat_bin = os.environ.get("HERDR_CHAT_BIN") or HERDR_CHAT_DEFAULT
        argv = ([sys.executable] if chat_bin.endswith(".py") else []) + [
            chat_bin,
            "send",
            "--durable",
            "--art",
            "nachricht",
            "--betreff",
            WAKEUP_BETREFF,
            "--ignore-limit-guard",
            "--sender-label",
            WAKEUP_SENDER_LABEL,
            "--worktree",
            safe_cwd,
            "--direkt",
            "--ring-class",
            ring_class,
            pane_id,
            text,
        ]
        try:
            sent = subprocess.run(
                argv,
                cwd=safe_cwd,
                env=_wakeup_clean_env(),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"wakeup_sent": False, "wakeup_status": f"send_failed: {exc}"}
        if sent.returncode != 0:
            err_line = next((ln.strip() for ln in (sent.stderr or "").splitlines() if ln.strip()), "")
            detail = f" ({err_line[:120]})" if err_line else ""
            return {"wakeup_sent": False, "wakeup_status": f"send_failed: exit {sent.returncode}{detail}"}
        sent_ok = True

        deadline = time.monotonic() + work_timeout_s
        while True:
            if _pane_status(herdr, pane_id) == "working":
                return {"wakeup_sent": True, "wakeup_status": "working_seen"}
            if time.monotonic() > deadline:
                return {"wakeup_sent": True, "wakeup_status": "no_working_seen"}
            time.sleep(poll_s)
    except CliError as exc:
        return {"wakeup_sent": sent_ok, "wakeup_status": f"beobachtung_fehlgeschlagen: {exc}"}


def _bounce_steps(herdr, root, plan, heal_result, exit_timeout_s, start_timeout_s, shell_timeout_s, poll_s):
    pane_id = plan["pane_id"]
    conv = plan["conversation_id"]
    herdr.run(pane_id, "/exit")
    deadline = time.monotonic() + exit_timeout_s
    while (root / str(plan["pid"])).exists():
        if time.monotonic() > deadline:
            return {**plan, "status": "failed", "stage": "exit", "heal": heal_result,
                    "recommended_action": "herdr-mutter-kind"}
        time.sleep(poll_s)
    leftover = [r for r in scan_agy_processes(root) if r["pane_id"] == pane_id]
    if leftover:
        return {**plan, "status": "failed", "stage": "exit", "heal": heal_result,
                "recommended_action": "herdr-mutter-kind", "leftover_pids": [r["pid"] for r in leftover]}

    deadline = time.monotonic() + shell_timeout_s
    while True:
        try:
            names = herdr.foreground_names(pane_id)
        except CliError as exc:
            return {**plan, "status": "failed", "stage": "shell", "heal": heal_result, "error": str(exc),
                    "recommended_action": "herdr-mutter-kind"}
        if names and all(name in SHELL_NAMES for name in names):
            break
        if time.monotonic() > deadline:
            return {**plan, "status": "failed", "stage": "shell", "heal": heal_result, "foreground": names,
                    "recommended_action": "herdr-mutter-kind"}
        time.sleep(poll_s)

    adapter = ADAPTERS.get(plan.get("provider") or "agy")
    if adapter is not None:
        try:
            with switch_lock():
                post_exit_heal = heal_locked(adapter)
        except (CliError, OSError) as exc:
            return {**plan, "status": "failed", "stage": "heal", "heal": heal_result, "error": str(exc),
                    "recommended_action": "herdr-mutter-kind"}
        if post_exit_heal == "unreadable":
            return {**plan, "status": "failed", "stage": "heal", "heal": "unreadable",
                    "recommended_action": "herdr-mutter-kind"}
        heal_result = post_exit_heal

    try:
        restart_cmd = f"cd {_shell_quote(plan['cwd'])} && agy --conversation {_shell_quote(conv)}"
        if plan.get("model"):
            restart_cmd += f" --model {_shell_quote(plan['model'])}"
        herdr.run(pane_id, restart_cmd)
    except CliError as exc:
        # Der alte Prozess ist bereits beendet. Ein Fehler beim Senden wird als Ergebnis gemeldet, nicht erneut gesendet:
        # herdr kann den Befehl trotz Fehlers angenommen haben.
        return {**plan, "status": "failed", "stage": "start", "heal": heal_result, "error": str(exc),
                "recommended_action": "herdr-mutter-kind"}
    deadline = time.monotonic() + start_timeout_s
    while True:
        new = [r for r in scan_agy_processes(root) if r["pane_id"] == pane_id and r["conversation_id"] == conv]
        if new:
            return {**plan, "status": "ok", "stage": "start", "heal": heal_result, "new_pid": new[0]["pid"],
                    "recommended_action": "in_place_resume"}
        if time.monotonic() > deadline:
            return {**plan, "status": "failed", "stage": "start", "heal": heal_result,
                    "recommended_action": "herdr-mutter-kind"}
        time.sleep(poll_s)


def _shell_quote(value: str) -> str:
    return shlex.quote(value)


def cmd_stale_panes(adapter: AgyAdapter, as_json: bool) -> str:
    reg = load_registry()
    switch_epoch = provider_block(reg, adapter).get("switch_epoch")
    panes = find_stale_panes(proc_root(), switch_epoch)
    if as_json:
        return json.dumps(panes, indent=2, ensure_ascii=False)
    return "\n".join(f"pid {p['pid']} pane {p['pane_id']} ({p['cmdline_kind']})" for p in panes) or "Keine veralteten Panes."


# ---------------------------------------------------------------------------
# install-watcher: systemd-user-Units schreiben, nicht aktivieren
# ---------------------------------------------------------------------------


def watcher_units(adapter: AgyAdapter) -> dict[str, str]:
    base = f"llm-account-{adapter.name}-heal"
    path_unit = (
        "[Unit]\n"
        f"Description=llm-account: Wächter für das {adapter.name}-Live-Token\n\n"
        "[Path]\n"
        f"PathChanged=%h/{adapter.token_rel.as_posix()}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    service_unit = (
        "[Unit]\n"
        f"Description=llm-account: Heal für {adapter.name}\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=%h/.local/bin/llm-account heal {adapter.name}\n"
    )
    return {f"{base}.path": path_unit, f"{base}.service": service_unit}


def cmd_install_watcher(adapter: AgyAdapter, dry_run: bool, unit_dir: str | None) -> str:
    units = watcher_units(adapter)
    if dry_run:
        return "\n".join(f"--- {name} ---\n{content}" for name, content in units.items())
    target = Path(unit_dir or DEFAULT_UNIT_DIR).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    for name, content in units.items():
        atomic_write(target / name, content.encode("utf-8"), mode=0o644)
    names = " ".join(units)
    return (
        f"Units geschrieben nach {target}. Nicht aktiviert; aktivieren mit: "
        f"systemctl --user enable --now {names.split()[0]}"
    )


# ---------------------------------------------------------------------------
# install-heal-timer: inotify-freier Heal-Takt per systemd-user-Timer
# ---------------------------------------------------------------------------

HEAL_TIMER_MIN_INTERVAL = 5
HEAL_TIMER_MAX_INTERVAL = 3600
INOTIFY_INSTANCES_PATH = Path("/proc/sys/fs/inotify/max_user_instances")


def heal_timer_units(adapter: AgyAdapter, interval: int) -> dict[str, str]:
    base = f"llm-account-{adapter.name}-heal"
    accuracy_s = 1 if interval <= 10 else 5
    timer_unit = (
        "[Unit]\n"
        f"Description=llm-account: Heal-Takt für {adapter.name} (ohne inotify)\n\n"
        "[Timer]\n"
        "OnBootSec=10s\n"
        "OnActiveSec=10s\n"
        f"OnUnitActiveSec={interval}s\n"
        f"AccuracySec={accuracy_s}s\n"
        f"Unit={base}.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    service_unit = (
        "[Unit]\n"
        f"Description=llm-account: Heal für {adapter.name}\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=%h/.local/bin/llm-account heal {adapter.name}\n"
    )
    return {f"{base}.timer": timer_unit, f"{base}.service": service_unit}


def inotify_instance_limit(path: Path = INOTIFY_INSTANCES_PATH) -> int | None:
    """Preflight-Befund für das Protokoll; der Timer selbst braucht kein inotify."""
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _systemctl_user(args: list[str], *, check: bool = True) -> None:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if check:
            raise CliError(f"systemctl --user {' '.join(args)} nicht ausführbar: {exc}", 3)
        return
    if check and proc.returncode != 0:
        detail = proc.stderr.strip()[:300]
        raise CliError(f"systemctl --user {' '.join(args)} fehlgeschlagen (Exit {proc.returncode}): {detail}", 3)


def _is_own_legacy_path_unit(text: str) -> bool:
    """Eigene Legacy-Unit nur mit llm-account-Marker und Path-Trigger; fremde Units bleiben unberührt."""
    return "llm-account" in text and ("PathChanged=" in text or "PathModified=" in text)


def _remove_legacy_wants_links(target: Path, legacy_name: str) -> list[str]:
    """Entfernt alte .wants-Verweise auf die .path-Unit, unabhängig von systemctl.

    Fremde, lebende Symlinks mit anderem Ziel bleiben unangetastet.
    """
    removed: list[str] = []
    for wants in ("default.target.wants", "timers.target.wants"):
        entry = target / wants / legacy_name
        if not (entry.is_symlink() or entry.exists()):
            continue
        if entry.is_symlink() and entry.exists() and os.path.basename(os.readlink(entry)) != legacy_name:
            continue
        entry.unlink()
        removed.append(f"{wants}/{legacy_name}")
    return removed


def _ensure_timer_wants_link(target: Path, timer_name: str) -> str:
    wants = target / "timers.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / timer_name
    rel = f"../{timer_name}"
    if link.is_symlink() and os.readlink(link) == rel:
        return "unveraendert"
    if link.is_symlink() or link.exists():
        link.unlink()
    os.symlink(rel, link)
    return "angelegt"


AUTOSWITCH_TIMER_MIN_INTERVAL = 15
AUTOSWITCH_TIMER_MAX_INTERVAL = 3600


def _activate_systemd_timer(
    target: Path,
    service_name: str,
    timer_name: str,
    activate: bool,
) -> tuple[bool, str | None, str]:
    custom_dir = target.resolve() != Path(DEFAULT_UNIT_DIR).expanduser().resolve()
    service_abs = (target / service_name).resolve()
    timer_abs = (target / timer_name).resolve()
    if custom_dir:
        activation_command = (
            f"systemctl --user link {shlex.quote(str(service_abs))} && "
            f"systemctl --user enable --now {shlex.quote(str(timer_abs))}"
        )
    else:
        activation_command = f"systemctl --user enable --now {timer_name}"

    activated = False
    systemctl_error: str | None = None
    if activate:
        try:
            _systemctl_user(["daemon-reload"])
            if custom_dir:
                _systemctl_user(["link", str(service_abs)])
                _systemctl_user(["enable", "--now", str(timer_abs)])
            else:
                _systemctl_user(["enable", "--now", timer_name])
            activated = True
        except CliError as exc:
            systemctl_error = str(exc)
    return activated, systemctl_error, activation_command


def _inotify_warning(limit: int | None) -> str | None:
    if limit is not None and limit < 512:
        return (
            f"fs.inotify.max_user_instances={limit} ist niedrig (< 512); Timer selbst braucht 0 "
            "inotify-Instanzen, Host-sysctl sollte trotzdem auf >= 4096 erhöht werden."
        )
    return None


def _format_timer_result(
    result: dict[str, Any],
    *,
    target: Path,
    interval: int,
    activate: bool,
    as_json: bool,
) -> str:
    if as_json:
        return json.dumps(result, indent=2, ensure_ascii=False)
    lines = [f"Timer geschrieben nach {target} ({interval} s)."]
    if activate and result["systemctl_error"] is None:
        lines.append("Timer aktiviert.")
    elif activate:
        lines.append(f"Live-Aktivierung NICHT erfolgt: {result['systemctl_error']}")
        lines.append(f"Nachholen mit: {result['activation_command']}")
    else:
        lines.append(f"Nicht aktiviert; aktivieren mit: {result['activation_command']}")
    if result.get("inotify_warning"):
        lines.append(f"Warnung: {result['inotify_warning']}")
    return "\n".join(lines)


def cmd_install_heal_timer(
    adapter: AgyAdapter,
    interval: int,
    unit_dir: str | None,
    activate: bool,
    as_json: bool,
) -> str:
    if not HEAL_TIMER_MIN_INTERVAL <= interval <= HEAL_TIMER_MAX_INTERVAL:
        raise CliError(
            f"--interval muss zwischen {HEAL_TIMER_MIN_INTERVAL} und {HEAL_TIMER_MAX_INTERVAL} Sekunden liegen.", 2
        )
    target = Path(unit_dir or DEFAULT_UNIT_DIR).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    limit = inotify_instance_limit()
    units = heal_timer_units(adapter, interval)
    for name, content in units.items():
        atomic_write(target / name, content.encode("utf-8"), mode=0o644)

    timer_name = f"llm-account-{adapter.name}-heal.timer"
    service_name = f"llm-account-{adapter.name}-heal.service"
    legacy_name = f"llm-account-{adapter.name}-heal.path"
    legacy = target / legacy_name
    legacy_removed = False
    legacy_foreign = False
    if legacy.exists():
        owned = legacy.is_file() and _is_own_legacy_path_unit(legacy.read_text(encoding="utf-8", errors="replace"))
        if owned:
            if activate:
                _systemctl_user(["disable", "--now", legacy_name], check=False)
            legacy.unlink()
            legacy_removed = True
        else:
            legacy_foreign = True
    # Fremde Unit samt ihrer Wants-Links unberührt lassen.
    removed_wants = [] if legacy_foreign else _remove_legacy_wants_links(target, legacy_name)
    timer_link = _ensure_timer_wants_link(target, timer_name)
    activated, systemctl_error, activation_command = _activate_systemd_timer(
        target, service_name, timer_name, activate
    )
    warning = _inotify_warning(limit)

    result = {
        "provider": adapter.name,
        "timer": str(target / timer_name),
        "interval_seconds": interval,
        "unit_dir": str(target),
        "legacy_path_unit_removed": legacy_removed,
        "removed_legacy_wants": removed_wants,
        "timer_wants_link": timer_link,
        "activated": activated,
        "systemctl_error": systemctl_error,
        "activation_command": activation_command,
        "inotify_max_user_instances": limit,
        "inotify_warning": warning,
    }
    return _format_timer_result(result, target=target, interval=interval, activate=activate, as_json=as_json)


# ---------------------------------------------------------------------------
# auto-switch & install-autoswitch-timer (DRAIN-TO-ZERO + FEFO-Rückwechsel)
# ---------------------------------------------------------------------------


def _validate_finite_range(name: str, value: Any, low: float, high: float, *, integer: bool = False) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CliError(f"{name} muss eine Zahl sein (erhalten: {value!r}).", 2)
    if integer and not isinstance(value, int):
        raise CliError(f"{name} muss eine ganze Zahl sein (erhalten: {value!r}).", 2)
    if not math.isfinite(value) or not (low <= value <= high):
        raise CliError(f"{name} muss zwischen {low} und {high} liegen (erhalten: {value!r}).", 2)
    return value


def _validate_auto_switch_args(
    max_quota_age: float,
    cooldown: float,
    max_bounces: int,
    quiet_recheck: float,
) -> tuple[float, float, int, float]:
    age = float(_validate_finite_range("--max-quota-age", max_quota_age, 10, 3600))
    cd = float(_validate_finite_range("--cooldown", cooldown, 0, 86400))
    bounces = int(_validate_finite_range("--max-bounces", max_bounces, 0, 10, integer=True))
    quiet = float(_validate_finite_range("--quiet-recheck", quiet_recheck, 0.0, 300.0))
    return age, cd, bounces, quiet


def _active_slot_ids(block: dict[str, Any]) -> list[str]:
    return [s["id"] for s in block.get("slots", []) if isinstance(s, dict) and s.get("state") == ACTIVE]


def _cache_snapshot_matches_block(
    snap: dict[str, Any] | None,
    adapter: AgyAdapter,
    block: dict[str, Any],
    now: float,
    max_quota_age: float,
) -> tuple[bool, float]:
    if not isinstance(snap, dict) or snap.get("version") != 1:
        return False, float("inf")
    updated = snap.get("updated_epoch")
    if isinstance(updated, bool) or not isinstance(updated, (int, float)) or not math.isfinite(updated):
        return False, float("inf")
    age = now - float(updated)
    if age < 0 or age > max_quota_age or float(updated) > now + 60:
        return False, age
    providers = snap.get("providers")
    if not isinstance(providers, dict):
        return False, age
    prov = providers.get(adapter.name)
    if not isinstance(prov, dict):
        return False, age
    if prov.get("active_account") != block.get("active_account"):
        return False, age
    if prov.get("switch_epoch") != block.get("switch_epoch"):
        return False, age
    accounts = prov.get("accounts")
    if not isinstance(accounts, list):
        return False, age
    for acc in accounts:
        # Kaputte Struktur (kein dict, id kein str, Lane kein dict) ist ein Cache-Miss statt eines Crashes.
        if not isinstance(acc, dict) or not isinstance(acc.get("id"), str):
            return False, age
        lanes = acc.get("lanes")
        if not isinstance(lanes, dict) or not isinstance(lanes.get(adapter.primary_lane), dict):
            return False, age
    expected_ids = _active_slot_ids(block)
    snap_ids = [acc["id"] for acc in accounts]
    if set(snap_ids) != set(expected_ids) or len(snap_ids) != len(expected_ids):
        return False, age
    return True, age


def model_catalog_file() -> Path:
    return Path(os.environ.get("LLM_ACCOUNT_MODEL_CATALOG_FILE") or DEFAULT_MODEL_CATALOG_FILE).expanduser()


def dispatch_settings_file() -> Path | None:
    """Pfad zur Dispatcher-Einstellung (`DISPATCH_ROUTING_SETTINGS_FILE` oder Standard).

    Ist die Umgebungsvariable gesetzt, aber leer, enthält NUL oder ist nicht absolut, wird
    fail-safe `None` geliefert (Rückfall auf Katalog statt stiller Zugriff auf Live-Datei).
    """
    if "DISPATCH_ROUTING_SETTINGS_FILE" in os.environ:
        raw = os.environ["DISPATCH_ROUTING_SETTINGS_FILE"]
        if not raw or "\x00" in raw:
            return None
        p = Path(raw)
        if not p.is_absolute():
            return None
        return p
    return Path(DEFAULT_DISPATCH_SETTINGS_FILE).expanduser()


def _read_config_json_safe(path: Path | None) -> dict[str, Any] | None:
    """Liest Konfigurations-JSON strikt ohne Symlink, Symlink-Elternordner oder FIFO-Blockade."""
    if path is None:
        return None
    try:
        if path.parent.is_symlink():
            return None
    except (OSError, ValueError):
        return None
    return _read_json_nofollow(path)


def _has_alternative_above_threshold(
    accounts: list[dict[str, Any]],
    active_slot: str | None,
    lane: str,
    threshold: float,
    quarantined_slots: set[str] | None = None,
) -> bool:
    """Prüft, ob ein anderer aktiver, ungesperrter Slot strikt über `threshold` auf beiden Achsen liegt."""
    quarantined = quarantined_slots or set()
    for acc in accounts:
        if not isinstance(acc, dict) or acc.get("state") != ACTIVE or acc.get("auth_state") != AUTH_OK:
            continue
        slot_id = acc.get("id")
        if not isinstance(slot_id, str) or not slot_id or slot_id == active_slot or slot_id in quarantined:
            continue
        lanes = acc.get("lanes")
        lane_data = lanes.get(lane) if isinstance(lanes, dict) else None
        if not isinstance(lane_data, dict):
            continue
        w = lane_data.get("weekly_pct")
        if not isinstance(w, (int, float)) or isinstance(w, bool) or not math.isfinite(w):
            continue
        h = _effective_five_hour_pct(lane_data)
        if h is None:
            continue
        if w > threshold and h > threshold:
            return True
    return False


def _lane_switch_thresholds(
    dispatcher_floors: dict[str, float] | None,
    lane: str,
) -> tuple[float, float, float, float]:
    """Liefert `(primary_floor, switch_threshold, return_weekly_min, return_five_hour_min)`."""
    floors_map = dispatcher_floors or {}
    primary_floor = float(floors_map.get(lane, 0.0) or 0.0)
    if not math.isfinite(primary_floor) or primary_floor < 0.0:
        primary_floor = 0.0
    if primary_floor > 0.0:
        switch_threshold = max(
            float(DRAIN_ZERO_THRESHOLD_PCT),
            primary_floor + float(RESERVE_SWITCH_BUFFER_PCT),
        )
        return_weekly_min = switch_threshold + float(RESERVE_RETURN_HYSTERESIS_PCT)
        return_five_hour_min = max(
            float(FEFO_RETURN_FIVE_HOUR_MIN_PCT),
            switch_threshold + float(RESERVE_RETURN_HYSTERESIS_PCT),
        )
    else:
        switch_threshold = float(DRAIN_ZERO_THRESHOLD_PCT)
        return_weekly_min = switch_threshold
        return_five_hour_min = float(FEFO_RETURN_FIVE_HOUR_MIN_PCT)
    return primary_floor, switch_threshold, return_weekly_min, return_five_hour_min


def _load_dispatcher_lane_floors(
    provider_name: str,
    lanes: tuple[str, ...],
    *,
    catalog_path: Path | None = None,
    settings_path: Path | None = None,
) -> dict[str, float]:
    """Liest Dispatcher-Reserve-Floors je Lane aus `settings.json` und `model-catalog.json` (max gilt).

    Sichert die Anti-Deadlock-Invariante `switch_threshold >= dispatcher_reserve_floor`, damit
    `auto-switch` nie unterhalb des Dispatcher-Reserve-Floors auf `0 %` wartet. Ungültige oder
    unlesbare Einstellungen fallen fail-safe auf den Katalogwert zurück.
    """
    prov = (provider_name or "").strip().lower()
    if not prov:
        return {}
    lane_set = set(lanes)
    result: dict[str, float] = {}

    c_path = catalog_path if catalog_path is not None else model_catalog_file()
    raw = _read_config_json_safe(c_path)
    if raw is not None:
        profiles = raw.get("profiles")
        dispatcher = profiles.get("dispatcher") if isinstance(profiles, dict) else None
        floors_raw = dispatcher.get("floors") if isinstance(dispatcher, dict) else None
        if isinstance(floors_raw, dict):
            for key, cfg in floors_raw.items():
                if not isinstance(cfg, dict):
                    continue
                k = str(key or "").strip().lower()
                if k != prov and not k.startswith(f"{prov}_"):
                    continue
                raw_min = cfg.get("min_percent")
                if not isinstance(raw_min, (int, float)) or isinstance(raw_min, bool) or not math.isfinite(raw_min):
                    continue
                pct = max(0.0, min(100.0, float(raw_min)))
                scope = str(cfg.get("scope") or "").strip().lower()
                if scope in lane_set:
                    result[scope] = max(result.get(scope, 0.0), pct)
                elif scope == "all_models" and k == prov:
                    for ln in lanes:
                        result[ln] = max(result.get(ln, 0.0), pct)

    s_path = settings_path if settings_path is not None else dispatch_settings_file()
    settings_raw = _read_config_json_safe(s_path)
    if settings_raw is not None:
        providers_raw = settings_raw.get("providers")
        if isinstance(providers_raw, dict):
            for key, cfg in providers_raw.items():
                if not isinstance(cfg, dict):
                    continue
                k = str(key or "").strip().lower()
                if k != prov and not k.startswith(f"{prov}_"):
                    continue
                lane = DISPATCH_PROVIDER_LANE_MAP.get(k)
                if lane not in lane_set:
                    continue
                raw_reserve = cfg.get("reservePercent")
                if (
                    not isinstance(raw_reserve, (int, float))
                    or isinstance(raw_reserve, bool)
                    or not math.isfinite(raw_reserve)
                ):
                    continue
                if raw_reserve < 0.0 or raw_reserve > 100.0:
                    continue
                result[lane] = max(result.get(lane, 0.0), float(raw_reserve))
    return result


def _is_emergency_trigger_reason(trigger_reason: str | None) -> bool:
    if not trigger_reason:
        return False
    return trigger_reason in EMERGENCY_TRIGGER_REASONS or trigger_reason.startswith("sub_lane_")


def _evaluate_auto_switch_decision(
    accounts: list[dict[str, Any]],
    active_slot: str | None,
    lane: str,
    *,
    reactive_exhausted: bool = False,
    quarantined_slots: set[str] | None = None,
    sibling_lanes: tuple[str, ...] = (),
    dispatcher_floors: dict[str, float] | None = None,
    preferred_slot: str | None = None,
) -> dict[str, Any]:
    active_accounts = [a for a in accounts if isinstance(a, dict) and a.get("state") == ACTIVE]
    quarantined = quarantined_slots or set()
    floors_map = dispatcher_floors or {}
    primary_floor, primary_switch_threshold, return_weekly_min, return_five_hour_min = _lane_switch_thresholds(
        floors_map, lane
    )
    extra_lanes = tuple(sibling for sibling in sibling_lanes if sibling and sibling != lane)

    def _lane_data(acc: dict[str, Any], lane_name: str) -> dict[str, Any]:
        lanes = acc.get("lanes")
        return lanes.get(lane_name) or {} if isinstance(lanes, dict) else {}

    def _lane(acc: dict[str, Any]) -> dict[str, Any]:
        return _lane_data(acc, lane)

    def _lane_pct(acc: dict[str, Any], lane_name: str, field: str) -> int | float | None:
        val = _lane_data(acc, lane_name).get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return val
        return None

    def _pct(acc: dict[str, Any], field: str) -> int | float | None:
        return _lane_pct(acc, lane, field)

    def _weekly(acc: dict[str, Any]) -> int | float | None:
        return _pct(acc, "weekly_pct")

    def _five_hour(acc: dict[str, Any]) -> int | float | None:
        return _effective_five_hour_pct(_lane(acc))

    def _lane_five_hour(acc: dict[str, Any], lane_name: str) -> int | float | None:
        return _effective_five_hour_pct(_lane_data(acc, lane_name))

    def _reset(acc: dict[str, Any]) -> float | None:
        return iso_to_epoch(_lane(acc).get("weekly_reset"))

    def _ok(acc: dict[str, Any]) -> bool:
        return (
            acc.get("auth_state") == AUTH_OK
            and _weekly(acc) is not None
            and _five_hour(acc) is not None
        )

    def _drained(acc: dict[str, Any]) -> bool:
        if not _ok(acc):
            return True
        return _weekly(acc) <= primary_switch_threshold or _five_hour(acc) <= primary_switch_threshold  # type: ignore[operator]

    def _reserve_healthy(acc: dict[str, Any]) -> bool:
        if not _ok(acc):
            return False
        healthy_weekly_min = max(float(FLOOR_PCT), return_weekly_min)
        healthy_five_hour_min = (
            return_five_hour_min if primary_floor > 0.0 else float(FEFO_FIVE_HOUR_MIN_PCT)
        )
        w = _weekly(acc)
        h = _five_hour(acc)
        return (
            w > primary_switch_threshold
            and w >= healthy_weekly_min
            and h > primary_switch_threshold
            and h >= healthy_five_hour_min
        )  # type: ignore[operator]

    def _sub_lane_exhausted(acc: dict[str, Any], sub_lane: str) -> bool:
        if acc.get("auth_state") != AUTH_OK:
            return False
        sw = _lane_pct(acc, sub_lane, "weekly_pct")
        sh = _lane_five_hour(acc, sub_lane)
        return (sw is not None and sw <= DRAIN_ZERO_THRESHOLD_PCT) or (
            sh is not None and sh <= DRAIN_ZERO_THRESHOLD_PCT
        )

    def _sub_lane_healthy(acc: dict[str, Any], sub_lane: str) -> bool:
        if acc.get("auth_state") != AUTH_OK:
            return False
        sw = _lane_pct(acc, sub_lane, "weekly_pct")
        if sw is None:
            return False
        sub_floor = float(floors_map.get(sub_lane, 0.0) or 0.0)
        if not math.isfinite(sub_floor) or sub_floor < 0.0:
            sub_floor = 0.0
        min_weekly = max(float(FLOOR_PCT), sub_floor)
        sh = _lane_five_hour(acc, sub_lane)
        return sw >= min_weekly and (sh is None or sh >= FEFO_FIVE_HOUR_MIN_PCT)

    def _any_sub_lane_exhausted(acc: dict[str, Any]) -> bool:
        return any(_sub_lane_exhausted(acc, sl) for sl in extra_lanes)

    def _fefo_return_ready(acc: dict[str, Any]) -> bool:
        if not _ok(acc):
            return False
        w = _weekly(acc)
        h = _five_hour(acc)
        weekly_ok = w >= return_weekly_min if primary_floor > 0.0 else w > primary_switch_threshold  # type: ignore[operator]
        return weekly_ok and h >= return_five_hour_min  # type: ignore[operator]

    active_entry = next((a for a in active_accounts if a.get("id") == active_slot), None)
    active_w = _weekly(active_entry) if active_entry is not None else None
    active_h = _five_hour(active_entry) if active_entry is not None else None

    def _result(
        action: str,
        *,
        target: dict[str, Any] | None = None,
        trigger_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "action": action,
            "target_slot": target.get("id") if target is not None else None,
            "trigger_reason": trigger_reason,
            "active_account": active_slot,
            "active_weekly_pct": active_w,
            "active_five_hour_pct": active_h,
            "target_weekly_pct": _weekly(target) if target is not None else None,
            "target_five_hour_pct": _five_hour(target) if target is not None else None,
        }

    # Von Simon bevorzugtes Konto: bleibt aktiv, solange es Guthaben hat, und kommt danach von selbst zurück.
    # Ist es leer, abgemeldet oder reaktiv gesperrt, gelten die normalen Regeln darunter.
    preferred = next((a for a in active_accounts if a.get("id") == preferred_slot), None) if preferred_slot else None
    if preferred is not None and preferred_slot not in quarantined:
        if preferred is active_entry:
            if not reactive_exhausted and not _drained(preferred):
                return _result("stay_healthy")
        elif _fefo_return_ready(preferred):
            return _result("switch", target=preferred, trigger_reason="preferred_account")

    # Pfad A: Aktives Konto muss verlassen werden.
    if active_entry is None or _drained(active_entry) or reactive_exhausted:
        if active_entry is None:
            trigger = "active_slot_missing"
        elif active_entry.get("auth_state") == AUTH_RELOGIN:
            trigger = "auth_relogin_required"
        elif not _ok(active_entry):
            trigger = "auth_unavailable"
        elif (active_w or 0) <= DRAIN_ZERO_THRESHOLD_PCT:
            trigger = "weekly_exhausted"
        elif (active_h or 0) <= DRAIN_ZERO_THRESHOLD_PCT:
            trigger = "five_hour_exhausted"
        elif (active_w or 0) <= primary_switch_threshold:
            trigger = "weekly_reserve_floor"
        elif (active_h or 0) <= primary_switch_threshold:
            trigger = "five_hour_reserve_floor"
        else:
            trigger = "reactive_quota_reached"

        others = [(idx, a) for idx, a in enumerate(active_accounts) if a.get("id") != active_slot and _ok(a)]
        non_q_others = [(idx, a) for idx, a in others if a.get("id") not in quarantined]
        # Bei reactive_quota_reached nie auf einen ebenfalls bereits reaktiv gesperrten Slot zurückwechseln (Anti-Ping-Pong).
        allow_quarantined_fallback = trigger != "reactive_quota_reached"
        preferred_others = non_q_others if (non_q_others or not allow_quarantined_fallback) else others
        tier1 = [(idx, a) for idx, a in preferred_others if _reserve_healthy(a)]
        if not tier1 and allow_quarantined_fallback and non_q_others:
            tier1 = [(idx, a) for idx, a in others if _reserve_healthy(a)]
        if tier1:
            _, best = min(
                tier1,
                key=lambda item: (
                    _reset(item[1]) if _reset(item[1]) is not None else float("inf"),
                    -(_five_hour(item[1]) or 0),
                    item[0],
                ),
            )
            return _result("switch", target=best, trigger_reason=trigger)

        def _pick_fallback(candidates: list[tuple[int, dict[str, Any]]]) -> dict[str, Any]:
            with_min_5h = [(idx, a) for idx, a in candidates if (_five_hour(a) or 0) >= FEFO_FIVE_HOUR_MIN_PCT]
            if with_min_5h:
                _, chosen = min(
                    with_min_5h,
                    key=lambda item: (
                        _reset(item[1]) if _reset(item[1]) is not None else float("inf"),
                        -(_five_hour(item[1]) or 0),
                        item[0],
                    ),
                )
                return chosen
            _, chosen = min(
                candidates,
                key=lambda item: (
                    -(_five_hour(item[1]) or 0),
                    _reset(item[1]) if _reset(item[1]) is not None else float("inf"),
                    item[0],
                ),
            )
            return chosen

        tier2 = [
            (idx, a)
            for idx, a in preferred_others
            if (_weekly(a) or 0) > primary_switch_threshold and (_five_hour(a) or 0) > primary_switch_threshold
        ]
        if not tier2 and allow_quarantined_fallback and non_q_others:
            tier2 = [
                (idx, a)
                for idx, a in others
                if (_weekly(a) or 0) > primary_switch_threshold and (_five_hour(a) or 0) > primary_switch_threshold
            ]
        active_hard_drained = (
            active_entry is None
            or not _ok(active_entry)
            or (active_w or 0) <= DRAIN_ZERO_THRESHOLD_PCT
            or (active_h or 0) <= DRAIN_ZERO_THRESHOLD_PCT
        )
        if not tier2:
            # Notfallstufe (E3): Ist das aktive Konto wirklich leer (<= 2 % auf einer Achse),
            # fehlend oder abgemeldet, darf es auf ein nutzbares Reservekonto (> 2 %) wechseln,
            # statt zwischen totem Konto und Reserve-Puffer zu blockieren.
            if active_hard_drained and primary_switch_threshold > float(DRAIN_ZERO_THRESHOLD_PCT):
                tier3 = [
                    (idx, a)
                    for idx, a in preferred_others
                    if (_weekly(a) or 0) > DRAIN_ZERO_THRESHOLD_PCT and (_five_hour(a) or 0) > DRAIN_ZERO_THRESHOLD_PCT
                ]
                if not tier3 and allow_quarantined_fallback and non_q_others:
                    tier3 = [
                        (idx, a)
                        for idx, a in others
                        if (_weekly(a) or 0) > DRAIN_ZERO_THRESHOLD_PCT
                        and (_five_hour(a) or 0) > DRAIN_ZERO_THRESHOLD_PCT
                    ]
                if tier3:
                    return _result("switch", target=_pick_fallback(tier3), trigger_reason=trigger)
            return _result("all_slots_exhausted", trigger_reason=trigger)

        active_must_leave = (
            active_hard_drained
            or (active_w or 0) <= primary_switch_threshold
            or (active_h or 0) <= primary_switch_threshold
            or reactive_exhausted
        )
        if active_must_leave:
            return _result("switch", target=_pick_fallback(tier2), trigger_reason=trigger)

        # Kein besserer Slot im Drain-Pfad: die FEFO-Rückwechselregeln (Pfad B) tragen die Hysterese
        # über ihr 18-Punkte-Band (Rückkehr erst ab 20 %, Drain-Schwelle bei 2 %).
        return _result("no_better_slot", trigger_reason=trigger)

    # Pfad A2: Sub-Lane-Erschöpfung (z. B. claude_gpt_weekly == 0 %) bei gesundem Reservekonto ->
    # vermeidet Schwellwert-Deadlock (active gemini > 2 %, aber claude_gpt tot und blockiert Tor-5/Sparring).
    for sub_lane in extra_lanes:
        if not _sub_lane_exhausted(active_entry, sub_lane):
            continue
        sub_candidates = [
            (idx, a)
            for idx, a in enumerate(active_accounts)
            if a.get("id") != active_slot
            and a.get("id") not in quarantined
            and _reserve_healthy(a)
            and _sub_lane_healthy(a, sub_lane)
        ]
        if sub_candidates:
            _, best = min(
                sub_candidates,
                key=lambda item: (
                    _reset(item[1]) if _reset(item[1]) is not None else float("inf"),
                    -(_five_hour(item[1]) or 0),
                    item[0],
                ),
            )
            return _result("switch", target=best, trigger_reason=f"sub_lane_{sub_lane}_exhausted")

    # Pfad B: Aktives Konto ist nicht leer -> smarter FEFO-Rückwechsel auf früher verfallendes Konto.
    # Anti-Ping-Pong: Wenn alle Sub-Lanes des aktiven Kontos gesund sind, nicht auf einen Slot mit
    # erschöpfter Sub-Lane (z. B. claude_gpt=0 %) zurückwechseln.
    active_sub_lanes_healthy = not _any_sub_lane_exhausted(active_entry)
    active_reset = _reset(active_entry)
    fefo_candidates = [
        (idx, a)
        for idx, a in enumerate(active_accounts)
        if a.get("id") != active_slot
        and a.get("id") not in quarantined
        and _fefo_return_ready(a)
        and (not active_sub_lanes_healthy or not _any_sub_lane_exhausted(a))
        and _reset(a) is not None
        and (active_reset is None or _reset(a) < active_reset)  # type: ignore[operator]
    ]
    if fefo_candidates:
        _, best = min(
            fefo_candidates,
            key=lambda item: (
                _reset(item[1]) if _reset(item[1]) is not None else float("inf"),
                -(_five_hour(item[1]) or 0),
                item[0],
            ),
        )
        return _result("switch", target=best, trigger_reason="fefo_earlier_reset_ready")

    # Pfad C: Aktives Konto bleibt gesund.
    return _result("stay_healthy")


def _sync_quotas_after_switch(
    adapter: AgyAdapter,
    snapshot: dict[str, Any],
    *,
    target_slot: str,
    switch_epoch: float | None,
    heal_result: str,
) -> None:
    updated_snap = copy.deepcopy(snapshot)
    updated_snap["heal"] = heal_result
    prov_out = updated_snap["providers"][adapter.name]
    prov_out["active_account"] = target_slot
    prov_out["switch_epoch"] = switch_epoch
    for acc in prov_out.get("accounts", []):
        if isinstance(acc, dict):
            acc["is_active"] = acc.get("id") == target_slot
    snap_epoch = float(updated_snap.get("updated_epoch") or time.time())
    prov_out["effective"] = {
        "lanes": {
            lane: _effective_lane(prov_out.get("accounts", []), lane, target_slot, snap_epoch)
            for lane in adapter.lanes
        }
    }
    atomic_write(
        state_dir() / QUOTA_SNAPSHOT_FILE,
        (json.dumps(updated_snap, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        mode=0o600,
        owner_only=True,
    )


def _try_acquire_bounce_lock() -> int | None:
    """Erwirbt den nicht-blockierenden Bounce-Lock oder gibt None zurück, wenn er belegt/nicht sperrbar ist."""
    root = ensure_state()
    lock_fd = -1
    try:
        lock_fd = os.open(
            root / AUTO_SWITCH_BOUNCE_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if lock_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        return None
    return lock_fd


def _flush_pending_handovers_if_any(
    *,
    defer_epoch: float | None = None,
    deferred_escalations: list[dict[str, Any]] | None = None,
) -> int:
    """Stellt offen gebliebene Drain-Handovers (status == 'handover_pending') zu und räumt abgelaufene Einträge auf.

    Instanziiert weder HerdrCli noch time.monotonic(), solange pending_handover leer ist.
    """
    state = _load_blocked_stale_state()
    pending = state.get("pending_handover") or {}
    outbox = state.get("nr1_outbox") or []
    if not pending and not outbox:
        return 0
    now = time.time()
    has_work = bool(outbox) or any(
        isinstance(info, dict)
        and (
            info.get("status") == "handover_pending"
            or (info.get("status") == "killing" and (now - float(info.get("created_at") or now)) >= 300.0)
            or (info.get("status") == "bounce_failed" and (now - float(info.get("created_at") or now)) >= DAY_S)
        )
        for info in pending.values()
    )
    if not has_work:
        return 0
    lock_fd = _try_acquire_bounce_lock()
    if lock_fd is None:
        return 0
    sent_count = 0
    try:
        state = _load_blocked_stale_state()
        pending = state.get("pending_handover") or {}
        dirty = False
        now = time.time()
        epoch_failures: dict[str, tuple[float | None, list[dict[str, Any]]]] = {}
        # Nicht zugestellte Sammelberichte aus früheren Läufen (nr1_outbox) werden hier erneut versucht.
        # Die Epoche des aktuellen Laufs wandert in die gemeinsame Liste, damit es nur einen Bericht je Lauf gibt.
        for entry in list(state.get("nr1_outbox") or []):
            if not isinstance(entry, dict) or not isinstance(entry.get("item"), dict):
                continue
            ep = entry.get("switch_epoch")
            ek = _escalation_epoch_key(ep)
            if deferred_escalations is not None and defer_epoch is not None and ek == _escalation_epoch_key(defer_epoch):
                deferred_escalations.append(entry["item"])
            else:
                epoch_failures.setdefault(ek, (ep, []))[1].append(entry["item"])
        for pid_key, info in list(pending.items()):
            if not isinstance(info, dict):
                pending.pop(pid_key, None)
                dirty = True
                continue
            st = info.get("status")
            age_s = now - float(info.get("created_at") or now)
            if st == "bounce_failed":
                if age_s >= DAY_S:
                    pending.pop(pid_key, None)
                    dirty = True
                continue
            if st == "killing":
                if age_s >= 300.0:
                    info["status"] = "bounce_failed"
                    item_epoch = info.get("switch_epoch")
                    fail_item = _build_drain_failure_item(
                        pid_key,
                        None,
                        info.get("stopped_processes"),
                        "aborted_during_kill",
                        info.get("cwd"),
                    )
                    if (
                        deferred_escalations is not None
                        and defer_epoch is not None
                        and item_epoch is not None
                        and _escalation_epoch_key(item_epoch) == _escalation_epoch_key(defer_epoch)
                    ):
                        if not _item_already_reported(state, item_epoch, fail_item):
                            _nr1_outbox_enqueue(state, [fail_item], switch_epoch=item_epoch, now=now)
                            deferred_escalations.append(fail_item)
                    else:
                        ek = _escalation_epoch_key(item_epoch)
                        if ek not in epoch_failures:
                            epoch_failures[ek] = (item_epoch, [])
                        epoch_failures[ek][1].append(fail_item)
                    dirty = True
                continue
            if st != "handover_pending":
                continue
            attempts = int(info.get("attempts") or 0)
            if attempts >= 5 or age_s >= 3600.0:
                pending.pop(pid_key, None)
                dirty = True
                continue
            target_slot = info.get("target_slot") or "das aktive Konto"
            stopped = info.get("stopped_processes") or []
            text = (
                f"Kontowechsel auf {target_slot} abgeschlossen. "
                f"Folgende Hintergrundprozesse wurden dafür sauber beendet: {_format_descendant_summary(stopped)}. "
                "Bitte starte sie neu, falls sie noch gebraucht werden."
            )
            ok, _detail = _send_herdr_message(
                pid_key,
                text,
                betreff=DRAIN_HANDOVER_BETREFF,
                cwd=info.get("cwd"),
                no_ring=True,
                timeout_s=5.0,
                direkt=True,
            )
            if ok:
                pending.pop(pid_key, None)
                dirty = True
                sent_count += 1
            else:
                info["attempts"] = attempts + 1
                dirty = True
        for ep, ep_items in epoch_failures.values():
            _sent_ok, esc_dirty = _flush_blocked_escalation_digest(
                state,
                ep_items,
                switch_epoch=ep,
            )
            if esc_dirty:
                dirty = True
        if dirty:
            _save_blocked_stale_state(state, fail_soft=True)
    finally:
        with contextlib.suppress(OSError):
            os.close(lock_fd)
    return sent_count


_ESCALATION_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(--?(?:token|secret|password|passwd|api[-_]?key|auth|bearer|credential)[=:\s]+)\S+"
)
_ESCALATION_BEARER_RE = re.compile(r"(?i)(bearer\s+)\S+")
_ESCALATION_TOKEN_RE = re.compile(
    r"\b(?:ya29\.[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AIza[A-Za-z0-9_-]{16,}|eyJ[A-Za-z0-9_-]{10,4096}\.[A-Za-z0-9_-]{10,4096}\.[A-Za-z0-9_-]{10,4096})\b"
)
_ESCALATION_REDACT_MAX_CHARS = 2048
_ESCALATION_DIGEST_MAX_BYTES = 48 * 1024


def _redact_escalation_text(text: str) -> str:
    """Entfernt versehentlich in Prozess-Kommandozeilen sichtbare Tokens oder Secrets."""
    cleaned = _ESCALATION_BEARER_RE.sub(r"\1<redacted>", text)
    cleaned = _ESCALATION_SECRET_ASSIGN_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _ESCALATION_TOKEN_RE.sub("<redacted>", cleaned)
    if len(cleaned) > _ESCALATION_REDACT_MAX_CHARS:
        cleaned = cleaned[:_ESCALATION_REDACT_MAX_CHARS] + "…"
    return cleaned


def _escalation_epoch_key(switch_epoch: float | None) -> str:
    if switch_epoch is None:
        return "none"
    try:
        return repr(float(switch_epoch))
    except (TypeError, ValueError):
        return str(switch_epoch)


def _is_epoch_escalated(blocked_state: dict[str, Any] | None, switch_epoch: float | None) -> bool:
    if not isinstance(blocked_state, dict):
        return False
    epochs = blocked_state.get("escalated_epochs")
    if not isinstance(epochs, dict):
        return False
    rec = epochs.get(_escalation_epoch_key(switch_epoch))
    return isinstance(rec, dict) and rec.get("escalated_at") is not None


def _prune_escalated_epochs(
    blocked_state: dict[str, Any],
    *,
    keep_epoch: float | None = None,
    now: float | None = None,
) -> bool:
    epochs = blocked_state.get("escalated_epochs")
    if not isinstance(epochs, dict) or not epochs:
        return False
    cur_now = time.time() if now is None else now
    keep_key = _escalation_epoch_key(keep_epoch) if keep_epoch is not None else None
    changed = False
    for ek, info in list(epochs.items()):
        if ek == keep_key:
            continue
        if not isinstance(info, dict):
            epochs.pop(ek, None)
            changed = True
            continue
        esc_at = info.get("escalated_at")
        try:
            age_s = cur_now - float(esc_at)
        except (TypeError, ValueError):
            epochs.pop(ek, None)
            changed = True
            continue
        if age_s >= 7 * DAY_S:
            epochs.pop(ek, None)
            changed = True
    return changed


def _escalation_item_key(item: dict[str, Any]) -> str:
    """Identität eines Eskalationseintrags innerhalb einer Epoche.

    Drain-Fehler: Pane + Art des Fehlers (Teil vor dem ersten Doppelpunkt der Ursache).
    Blockierte Panes: Pane + Prozess-PID + Schweregrad (stale -> urgent ist ein neuer Eintrag).
    """
    pane_id = str(item.get("pane_id") or "").strip()
    if item.get("kind") == "drain_failure":
        reason_kind = str(item.get("reason") or "drain_failed").split(":", 1)[0]
        return f"drain:{pane_id}:{reason_kind}"
    return f"blocked:{pane_id}:{item.get('agy_pid')}:{item.get('severity') or 'stale'}"


def _item_already_reported(blocked_state: dict[str, Any] | None, switch_epoch: float | None, item: dict[str, Any]) -> bool:
    if not isinstance(blocked_state, dict):
        return False
    epochs = blocked_state.get("escalated_epochs")
    rec = epochs.get(_escalation_epoch_key(switch_epoch)) if isinstance(epochs, dict) else None
    if not isinstance(rec, dict) or rec.get("escalated_at") is None:
        return False
    keys = rec.get("reported_keys")
    if isinstance(keys, list):
        return _escalation_item_key(item) in {str(k) for k in keys}
    # Altbestand (vor reported_keys): nur die Pane-Ebene ist bekannt.
    return str(item.get("pane_id") or "") in {str(p) for p in (rec.get("pane_ids") or [])}


def _nr1_outbox_enqueue(
    blocked_state: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    switch_epoch: float | None,
    now: float,
) -> bool:
    """Legt nicht zugestellte Einträge offen in blocked_state["nr1_outbox"] ab (dedupliziert je Epoche)."""
    outbox = blocked_state.get("nr1_outbox")
    if not isinstance(outbox, list):
        outbox = []
        blocked_state["nr1_outbox"] = outbox
    ek = _escalation_epoch_key(switch_epoch)
    present = {
        (_escalation_epoch_key(e.get("switch_epoch")), _escalation_item_key(e.get("item") or {}))
        for e in outbox
        if isinstance(e, dict)
    }
    changed = False
    for item in items:
        slot = (ek, _escalation_item_key(item))
        if slot in present:
            continue
        outbox.append({"switch_epoch": switch_epoch, "queued_at": now, "item": item})
        present.add(slot)
        changed = True
    before = len(outbox)
    outbox[:] = [e for e in outbox if isinstance(e, dict) and now - float(e.get("queued_at") or now) < 7 * DAY_S]
    return changed or len(outbox) != before


def _nr1_outbox_drop(blocked_state: dict[str, Any], switch_epoch: float | None, keys: set[str]) -> bool:
    outbox = blocked_state.get("nr1_outbox")
    if not isinstance(outbox, list) or not outbox:
        return False
    ek = _escalation_epoch_key(switch_epoch)
    kept = [
        e
        for e in outbox
        if not (
            isinstance(e, dict)
            and _escalation_epoch_key(e.get("switch_epoch")) == ek
            and _escalation_item_key(e.get("item") or {}) in keys
        )
    ]
    if len(kept) == len(outbox):
        return False
    blocked_state["nr1_outbox"] = kept
    return True


def _dedupe_escalation_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not str(item.get("pane_id") or "").strip():
            continue
        key = _escalation_item_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _format_blocked_escalation_item(item: dict[str, Any]) -> str:
    pane_id = str(item.get("pane_id") or "?")
    lbl = _redact_escalation_text(str(item.get("tab_label") or pane_id))
    if item.get("kind") == "drain_failure":
        reason = _redact_escalation_text(str(item.get("reason") or "drain_failed"))
        desc_str = _redact_escalation_text(_format_descendant_summary(item.get("stopped_processes") or []))
        return f"- {lbl} ({pane_id}) [drain_failed/{reason}]: Beendete Prozesse: {desc_str}."
    agy_pid = item.get("agy_pid")
    pid_part = f"PID {agy_pid}" if agy_pid is not None else "PID -"
    severity = str(item.get("severity") or "stale")
    detected_reason = str(item.get("detected_reason") or "blocked")
    blockers = item.get("blockers") or []
    blocker_str = ", ".join(_redact_escalation_text(str(b)) for b in blockers) or detected_reason
    extra_detail = item.get("extra_detail")
    detail_suffix = f" ({_redact_escalation_text(str(extra_detail))})" if extra_detail else ""
    active_descendants = item.get("active_descendants") or []
    desc_str = (
        _redact_escalation_text(_format_descendant_summary(active_descendants))
        if active_descendants
        else "keine"
    )
    return (
        f"- {lbl} ({pane_id}, {pid_part}) [{severity}/{detected_reason}]: "
        f"{blocker_str}{detail_suffix}. Kindprozesse: {desc_str}."
    )


def _format_blocked_escalation_digest_parts(
    items: list[dict[str, Any]], *, switch_epoch: float | None
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    deduped = _dedupe_escalation_items(items)
    epoch_label = str(int(switch_epoch)) if isinstance(switch_epoch, (int, float)) else "unbekannt"
    pane_count = len({str(it.get("pane_id")) for it in deduped})
    noun = "Alt-Pane" if pane_count == 1 else "Alt-Panes"
    header = f"AGY-Kontowechsel Sammelbericht (Epoche {epoch_label}, {pane_count} blockierte {noun}):"
    lines = [header]
    used_bytes = len(header.encode("utf-8"))
    included: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    for idx, item in enumerate(deduped):
        line = _format_blocked_escalation_item(item)
        line_bytes = len(line.encode("utf-8")) + 1
        if idx > 0 and used_bytes + line_bytes > _ESCALATION_DIGEST_MAX_BYTES:
            remaining = len(deduped) - idx
            lines.append(f"- ... (+{remaining} weitere, siehe `llm-account status`)")
            omitted = deduped[idx:]
            break
        lines.append(line)
        included.append(item)
        used_bytes += line_bytes
    return "\n".join(lines), included, omitted


def _format_blocked_escalation_digest(items: list[dict[str, Any]], *, switch_epoch: float | None) -> str:
    msg, _included, _omitted = _format_blocked_escalation_digest_parts(items, switch_epoch=switch_epoch)
    return msg


def _blocked_entry_severity(entry: dict[str, Any]) -> str:
    if entry.get("severity"):
        return str(entry["severity"])
    esc_key = entry.get("escalation_key")
    if isinstance(esc_key, str) and ":" in esc_key:
        return esc_key.rsplit(":", 1)[-1]
    if entry.get("reason") is not None:
        return "urgent" if entry.get("reason") in {"quota_reached", "auth_401"} else "stale"
    return "stale"


def _blocked_entry_matches_item(
    entry: dict[str, Any],
    item: dict[str, Any],
    *,
    switch_epoch: float | None,
) -> bool:
    item_pane = str(item.get("pane_id") or "").strip()
    if not item_pane:
        return False
    entry_pane = str(entry.get("pane_id") or item_pane).strip()
    if entry_pane != item_pane:
        return False
    if "switch_epoch" not in entry:
        return False
    if _escalation_epoch_key(entry.get("switch_epoch")) != _escalation_epoch_key(switch_epoch):
        return False
    if "agy_pid" not in entry or entry.get("agy_pid") != item.get("agy_pid"):
        return False
    return _blocked_entry_severity(entry) == str(item.get("severity") or "stale")


def _is_board_only_item(item: dict[str, Any]) -> bool:
    """Routine (blockiert, aber nicht dringend) steht auf der System-Tafel statt als Brief an nr1 (Track #755)."""
    return item.get("kind") != "drain_failure" and str(item.get("severity") or "stale") == "stale"


def _mark_board_only_items(
    blocked_state: dict[str, Any], items: list[dict[str, Any]], *, switch_epoch: float | None
) -> bool:
    """Merkt Tafel-Einträge als gemeldet; ein Wechsel stale -> urgent wird weiterhin per Brief gemeldet."""
    dirty = _nr1_outbox_drop(blocked_state, switch_epoch, {_escalation_item_key(it) for it in items})
    blocked_map = blocked_state.get("blocked")
    for item in items:
        entry = blocked_map.get(item["pane_id"]) if isinstance(blocked_map, dict) else None
        if (
            isinstance(entry, dict)
            and not entry.get("escalated_at")
            and _blocked_entry_matches_item(entry, item, switch_epoch=switch_epoch)
        ):
            entry["escalated_at"] = time.time()
            dirty = True
    return dirty


def _report_system_board(blocked_state: dict[str, Any]) -> bool:
    """Schreibt die llm-account-Zeile der System-Tafel aus dem aktuellen Stand; Fehler stören den Lauf nicht."""
    mothr_bin = os.environ.get("LLM_ACCOUNT_MOTHR_BIN", str(Path.home() / ".local" / "bin" / "mothr"))
    if not mothr_bin:
        return False
    blocked_map = blocked_state.get("blocked")
    stale = sorted(
        str(pane_id)
        for pane_id, entry in (blocked_map.items() if isinstance(blocked_map, dict) else ())
        if isinstance(entry, dict) and entry.get("escalated_at") and _blocked_entry_severity(entry) == "stale"
    )
    detail = f"{len(stale)} blockierte Alt-Panes: {', '.join(stale)}" if stale else "keine blockierten Alt-Panes"
    argv = [
        mothr_bin, "fleet", "system-board", "report",
        "--watcher=llm-account", "--source=agy-stale",
        f"--status={'warn' if stale else 'ok'}", f"--detail={detail[:160]}",
    ]
    try:
        done = subprocess.run(
            argv, cwd=_wakeup_safe_cwd(None), env=_wakeup_clean_env(),
            capture_output=True, text=True, timeout=10.0, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _prune_ghost_blocked_entries(herdr: Any = None, root: Path | None = None) -> dict[str, Any]:
    """Entfernt aus `blocked` nur Einträge ohne Herdr-Pane und ohne AGY-Prozess; andere Maps bleiben."""

    def result(ok: bool, removed: list[str] | None = None, error: str | None = None) -> dict[str, Any]:
        return {"ok": ok, "removed": removed or [], "error": error}

    blocked_map = _load_blocked_stale_state()["blocked"]
    if not blocked_map:
        return result(True)
    live_ids, agy_ids, probe_error = _living_pane_ids(herdr, root)
    if probe_error is not None:
        return result(False, error=probe_error)
    candidates = {pane_id for pane_id, _ in _partition_blocked_entries(blocked_map, live_ids, agy_ids)[1]}
    if not candidates:
        return result(True)
    lock_fd = _try_acquire_bounce_lock()
    if lock_fd is None:
        return result(False, error="lock_busy")
    try:
        state = _load_blocked_stale_state()
        # Nur Geister aus der ersten Sicht: später hinzugekommene Panes kennen die Live-Mengen noch nicht.
        ghosts = _partition_blocked_entries(state["blocked"], live_ids, agy_ids)[1]
        # Inhaltsgleich zum ersten Lesen: Eine wiederverwendete Pane-ID mit neuem Eintrag bleibt stehen.
        removed = [pane_id for pane_id, entry in ghosts if pane_id in candidates and entry == blocked_map[pane_id]]
        if not removed:
            return result(True)
        for pane_id in removed:
            del state["blocked"][pane_id]
        if not _save_blocked_stale_state(state, fail_soft=True):
            return result(False, error="save_failed")
    finally:
        with contextlib.suppress(OSError):
            os.close(lock_fd)
    # Ereignis und Tafel erst ohne Lock: Der Tafel-Subprozess kann bis zu 10 s laufen.
    with contextlib.suppress(Exception):
        log_event("prune_ghost_blocked_panes", removed=removed)
    with contextlib.suppress(Exception):
        _report_system_board(state)
    return result(True, removed)


def _prune_ghost_blocked_entries_safe(herdr: Any = None) -> None:
    """Anzeigepflege: Kein Fehler darf den Auto-Switch-Lauf abbrechen oder verändern."""
    try:
        _prune_ghost_blocked_entries(herdr)
    except Exception as exc:
        with contextlib.suppress(Exception):
            print(
                f"llm-account: Warnung: Geister-Bereinigung übersprungen ({type(exc).__name__}: {_einzeiler(exc)})",
                file=sys.stderr,
            )


def _flush_blocked_escalation_digest(
    blocked_state: dict[str, Any] | None,
    items: list[dict[str, Any]],
    *,
    switch_epoch: float | None,
    cwd: str | None = None,
) -> tuple[bool, bool]:
    """Sendet einen gebündelten Sammelbericht je Aufruf an nr1, nur mit noch nicht gemeldeten Einträgen.

    Nicht dringende Blocker gehen nicht in den Brief, sondern auf die System-Tafel (_report_system_board).

    Erfolgreich gemeldete Einträge (je Epoche in escalated_epochs[...]["reported_keys"]) werden gemerkt und
    nicht erneut gesendet. Ausgelassene Einträge (Digest-Größenlimit) sowie Fehlerfälle bleiben in nr1_outbox
    und werden im nächsten Lauf zugestellt. Rückgabe: (gesendet, Zustand geändert).
    """
    deduped = _dedupe_escalation_items(items)
    board_items = [it for it in deduped if _is_board_only_item(it)]
    deduped = [it for it in deduped if not _is_board_only_item(it)]
    board_dirty = bool(board_items) and blocked_state is not None and _mark_board_only_items(
        blocked_state, board_items, switch_epoch=switch_epoch
    )
    if not deduped:
        return False, board_dirty
    already_keys: set[str] = set()
    if blocked_state is not None:
        already_keys = {
            _escalation_item_key(it)
            for it in deduped
            if _item_already_reported(blocked_state, switch_epoch, it)
        }
        deduped = [it for it in deduped if not _item_already_reported(blocked_state, switch_epoch, it)]
        if not deduped:
            dropped = _nr1_outbox_drop(blocked_state, switch_epoch, already_keys) if already_keys else False
            return False, dropped or board_dirty
    digest_msg, included, omitted = _format_blocked_escalation_digest_parts(deduped, switch_epoch=switch_epoch)
    eff_cwd = (
        cwd
        or next((it.get("cwd") for it in included if it.get("cwd")), None)
        or next((it.get("cwd") for it in deduped if it.get("cwd")), None)
    )
    ok, _detail = _send_herdr_message(
        "nr1",
        digest_msg,
        betreff=DRAIN_ESCALATION_BETREFF,
        cwd=eff_cwd,
        no_ring=True,
    )
    if blocked_state is None:
        return ok, False
    now = time.time()
    if not ok:
        enqueued = _nr1_outbox_enqueue(blocked_state, deduped, switch_epoch=switch_epoch, now=now)
        return False, enqueued or board_dirty
    included_keys = {_escalation_item_key(it) for it in included}
    _nr1_outbox_drop(blocked_state, switch_epoch, included_keys | already_keys)
    if omitted:
        _nr1_outbox_enqueue(blocked_state, omitted, switch_epoch=switch_epoch, now=now)
    blocked_map = blocked_state.get("blocked")
    if isinstance(blocked_map, dict):
        for item in included:
            if item.get("kind") == "drain_failure":
                continue
            entry = blocked_map.get(item["pane_id"])
            if isinstance(entry, dict) and _blocked_entry_matches_item(
                entry, item, switch_epoch=switch_epoch
            ):
                entry["escalated_at"] = now
    epochs = blocked_state.setdefault("escalated_epochs", {})
    ek = _escalation_epoch_key(switch_epoch)
    prev = epochs.get(ek) if isinstance(epochs.get(ek), dict) else {}
    prev_keys = prev.get("reported_keys") if isinstance(prev.get("reported_keys"), list) else []
    prev_panes = prev.get("pane_ids") if isinstance(prev.get("pane_ids"), list) else []
    pane_ids = sorted({str(p) for p in prev_panes} | {str(it["pane_id"]) for it in included})
    epochs[ek] = {
        "switch_epoch": switch_epoch,
        "escalated_at": now,
        "pane_count": len(pane_ids),
        "pane_ids": pane_ids,
        "reported_keys": sorted({str(k) for k in prev_keys} | included_keys),
    }
    _prune_escalated_epochs(blocked_state, keep_epoch=switch_epoch, now=now)
    return True, True


def _flush_and_save_pending_escalations(
    pending_escalations: list[dict[str, Any]],
    *,
    switch_epoch: float | None,
) -> None:
    if not pending_escalations:
        return
    lock_fd = _try_acquire_bounce_lock()
    if lock_fd is None:
        return
    try:
        state = _load_blocked_stale_state()
        _sent_ok, dirty = _flush_blocked_escalation_digest(
            state,
            pending_escalations,
            switch_epoch=switch_epoch,
        )
        if dirty:
            _save_blocked_stale_state(state, fail_soft=True)
    finally:
        with contextlib.suppress(OSError):
            os.close(lock_fd)


def _record_and_maybe_escalate_blocked_pane(
    blocked_state: dict[str, Any],
    *,
    pane_id: str,
    agy_pid: int,
    switch_epoch: float | None,
    tab_label: str | None,
    role_profile: str | None,
    detected_reason: str,
    blockers: list[str],
    active_descendants: list[dict[str, Any]],
    cwd: str | None,
    extra_detail: str | None = None,
    pane_status: str | None = None,
    pending_escalations: list[dict[str, Any]] | None = None,
) -> bool:
    """Erfasst eine blockierte Stale-Pane in blocked_state und eskaliert dedupliziert/gebündelt an nr1.

    Eine regulär arbeitende Pane bei switch_epoch ohne Kindprozesse eskaliert erst nach
    WORKING_SWITCH_ESCALATE_AFTER_S; urgent, Kindprozesse und Zombie-Working bleiben bei DRAIN_ESCALATE_AFTER_S.
    """
    now = time.time()
    blocked_map = blocked_state.setdefault("blocked", {})
    existing = blocked_map.get(pane_id) if isinstance(blocked_map.get(pane_id), dict) else {}
    same_instance = (
        existing.get("agy_pid") == agy_pid
        and existing.get("switch_epoch") == switch_epoch
    )
    first_seen = float(existing.get("first_seen_epoch") or now) if same_instance else now
    severity = "urgent" if detected_reason in {"quota_reached", "auth_401"} else "stale"
    esc_key = f"{pane_id}:{agy_pid}:{switch_epoch}:{severity}"
    prev_esc_key = existing.get("escalation_key") if same_instance else None
    escalated_at = existing.get("escalated_at") if (same_instance and prev_esc_key == esc_key) else None

    entry: dict[str, Any] = {
        "pane_id": pane_id,
        "agy_pid": agy_pid,
        "switch_epoch": switch_epoch,
        "tab_label": tab_label,
        "role_profile": role_profile,
        "reason": detected_reason,
        "blockers": list(blockers),
        "active_descendants": [
            {
                "pid": d.get("pid"),
                "cmd": d.get("cmd"),
                "cwd": d.get("cwd"),
                "age_s": d.get("age_s"),
            }
            for d in (active_descendants or [])
        ],
        "first_seen_epoch": first_seen,
        "escalation_key": esc_key,
        "escalated_at": escalated_at,
    }
    if extra_detail:
        entry["detail"] = extra_detail
    blocked_map[pane_id] = entry

    # Regulär arbeitende Panes bei switch_epoch sind kein Hänger: erst nach 60 Min. eskalieren (Zombie-Working).
    is_regular_working_switch = (
        severity == "stale"
        and detected_reason == "switch_epoch"
        and pane_status == "working"
        and not active_descendants
    )
    escalate_after = WORKING_SWITCH_ESCALATE_AFTER_S if is_regular_working_switch else DRAIN_ESCALATE_AFTER_S
    esc_item: dict[str, Any] = {
        "kind": "blocked",
        "pane_id": pane_id,
        "agy_pid": agy_pid,
        "tab_label": tab_label,
        "severity": severity,
        "detected_reason": detected_reason,
        "blockers": list(blockers),
        "active_descendants": entry["active_descendants"],
        "extra_detail": extra_detail,
        "cwd": cwd,
    }
    # escalated_at gilt nur für denselben esc_key (gleiche Instanz, gleicher Schweregrad); ein Wechsel
    # stale -> urgent ist ein neuer Eintrag und wird gemeldet.
    should_escalate = (
        not _item_already_reported(blocked_state, switch_epoch, esc_item)
        and escalated_at is None
        and (severity == "urgent" or (now - first_seen) >= escalate_after)
    )
    if should_escalate:
        if pending_escalations is not None:
            pending_escalations.append(esc_item)
        else:
            _flush_blocked_escalation_digest(
                blocked_state,
                [esc_item],
                switch_epoch=switch_epoch,
                cwd=cwd,
            )
    return True


def _build_drain_failure_item(
    pane_id: str,
    tab_label: str | None,
    stopped_processes: list[dict[str, Any]] | None,
    reason: str,
    cwd: str | None,
) -> dict[str, Any]:
    return {
        "kind": "drain_failure",
        "pane_id": pane_id,
        "tab_label": tab_label,
        "stopped_processes": [
            {
                "pid": d.get("pid"),
                "cmd": d.get("cmd"),
                "cwd": d.get("cwd"),
                "age_s": d.get("age_s"),
            }
            for d in (stopped_processes or [])
            if isinstance(d, dict)
        ],
        "reason": reason,
        "cwd": cwd,
    }


def _escalate_drain_failure_to_nr1(
    pane_id: str,
    tab_label: str | None,
    stopped_processes: list[dict[str, Any]],
    reason: str,
    cwd: str | None,
    *,
    blocked_state: dict[str, Any] | None = None,
    switch_epoch: float | None = None,
    pending_escalations: list[dict[str, Any]] | None = None,
) -> bool:
    item = _build_drain_failure_item(pane_id, tab_label, stopped_processes, reason, cwd)
    if pending_escalations is not None:
        if blocked_state is None or not _item_already_reported(blocked_state, switch_epoch, item):
            if blocked_state is not None:
                _nr1_outbox_enqueue(blocked_state, [item], switch_epoch=switch_epoch, now=time.time())
            pending_escalations.append(item)
        return True
    sent_ok, dirty = _flush_blocked_escalation_digest(
        blocked_state,
        [item],
        switch_epoch=switch_epoch,
        cwd=cwd,
    )
    if dirty and blocked_state is not None:
        _save_blocked_stale_state(blocked_state, fail_soft=True)
    return sent_ok


def _wait_statusline_settle_after_kill(
    herdr_cli: Any,
    pane_id: str,
    *,
    settle_s: float = DRAIN_STATUSLINE_SETTLE_S,
    poll_s: float = 0.25,
) -> tuple[bool, str]:
    """Wartet kurz (max. 3 s) bis 1 task(s) nach Kind-Kill verschwindet; bricht bei working/active_turn ab."""
    deadline = time.time() + max(0.0, settle_s)
    while True:
        try:
            st = _pane_status(herdr_cli, pane_id)
            cur_screen = herdr_cli.screen_text(pane_id)
        except CliError as exc:
            return False, f"settle_probe_failed:{exc}"
        if st == "working" or statusline_active_turn(cur_screen):
            return False, "pane_became_active_after_kill"
        if not statusline_active(cur_screen):
            return True, "settled"
        if time.time() >= deadline:
            return False, "statusline_still_active"
        time.sleep(min(poll_s, max(0.01, deadline - time.time())))


def _pre_kill_drain_blocker(herdr_cli: Any, pane_id: str, *, allow_focused: bool = False) -> str | None:
    """Frische Vor-Kill-Prüfung unmittelbar vor dem Beenden reiner Idle-Daemons (fail-closed)."""
    try:
        fresh_pane = next((p for p in herdr_cli.pane_list() if p.get("pane_id") == pane_id), None)
        if fresh_pane is None:
            return "pre_kill_pane_missing"
        fresh_screen = herdr_cli.screen_text(pane_id)
    except CliError as exc:
        return f"pre_kill_probe_failed:{exc}"
    if fresh_pane.get("agent_status") not in READY_PANE_STATUSES:
        return f"pre_kill_pane_not_ready:{fresh_pane.get('agent_status')!r}"
    if composer_draft(fresh_screen) is not False:
        return "pre_kill_composer_draft_or_unknown"
    if statusline_active_turn(fresh_screen):
        return "pre_kill_active_turn"
    fresh_focus = focus_blockers(fresh_pane, allow_focused)
    if fresh_focus:
        return "pre_kill_" + ",".join(fresh_focus)
    return None


def _attempt_drain_bounce(
    adapter: AgyAdapter,
    *,
    herdr_cli: Any,
    proc: Path,
    pane_id: str,
    stale: dict[str, Any],
    plan: dict[str, Any],
    screen: str,
    detected_reason: str,
    current_switch_epoch: float | None,
    quiet_recheck: float,
    role_maps: tuple[dict[str, str], dict[str, str], tuple[str, ...]] | None,
    blocked_state: dict[str, Any],
    remaining_s_fn: Any,
    reg_block: dict[str, Any],
    quotas_snap: dict[str, Any] | None,
    pending_escalations: list[dict[str, Any]] | None = None,
    require_pure_daemon: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Deterministischer 4-Schritte-Drain-Bounce für ruhige, unfokussierte Panes mit Kindprozessen.

    Rückgabe:
      ("bounced", result_entry)
      ("skipped", skip_entry)
      ("budget_stop", None)
      ("not_eligible", reason_str)
    """
    agy_pid = int(stale["pid"])
    descendants = plan.get("active_descendants") or []
    if not descendants:
        return "not_eligible", "no_descendants"
    quiescent, q_reason = _check_descendants_quiescent(proc, agy_pid, descendants)
    if not quiescent:
        return "not_eligible", q_reason
    if require_pure_daemon:
        daemon_policy = _load_daemon_policy()
        if daemon_policy is None:
            return "not_eligible", "daemon_policy_unavailable"
        after_desc = find_active_descendants(proc, agy_pid)
        if after_desc:
            prev_map = {(int(r["pid"]), r.get("start_ticks")): r for r in descendants}
            daemon_cls = daemon_policy.classify_descendants(
                proc, after_desc, prev_by_key=prev_map, is_protected_fn=_is_protected_descendant
            )
        else:
            daemon_cls = daemon_policy.classify_descendants(
                proc, descendants, is_protected_fn=_is_protected_descendant
            )
        if not daemon_cls["is_pure_idle_listener_daemon"]:
            reasons = ",".join(daemon_cls.get("reasons") or ["active_work"])
            return "not_eligible", f"not_pure_idle_listener_daemon:{reasons}"

    active_slot = str(reg_block.get("active_account") or "das aktive Konto")
    now = time.time()
    announcements = blocked_state.setdefault("drain_announcements", {})
    prev_ann = announcements.get(pane_id) if isinstance(announcements.get(pane_id), dict) else None
    same_ann = (
        prev_ann is not None
        and prev_ann.get("agy_pid") == agy_pid
        and prev_ann.get("switch_epoch") == current_switch_epoch
    )
    # Bereits zugesagte 3-Minuten-Gnadenfrist immer einhalten (außer der Screen zeigt jetzt hart quota_reached/auth_401).
    if same_ann and detected_reason not in {"quota_reached", "auth_401"}:
        elapsed = now - float(prev_ann.get("announced_at") or now)
        if elapsed < DRAIN_GRACE_SECONDS:
            return "skipped", {
                "pane_id": pane_id,
                "pid": agy_pid,
                "status": "skipped",
                "recommended_action": plan["recommended_action"],
                "blockers": plan["blockers"],
                "detected_reason": detected_reason,
                "detail": "drain_grace_waiting",
            }
    else:
        old_dead = _is_old_account_dead(detected_reason, stale, reg_block, quotas_snap, adapter)
        if not old_dead and not same_ann:
            warn_text = (
                f"Automatischer Kontowechsel auf {active_slot} in {int(DRAIN_GRACE_SECONDS // 60)} Minuten. "
                f"Folgende Hintergrundprozesse werden dafür sauber beendet (SIGTERM): "
                f"{_format_descendant_summary(descendants)}. "
                "Falls noch etwas gesichert werden muss, bitte jetzt sichern — nach dem Wechsel melde ich mich zum Neustart."
            )
            ok, detail = _send_herdr_message(
                pane_id,
                warn_text,
                betreff=DRAIN_WARN_BETREFF,
                cwd=plan.get("cwd"),
                no_ring=True,
                direkt=True,
            )
            if ok:
                announcements[pane_id] = {
                    "agy_pid": agy_pid,
                    "switch_epoch": current_switch_epoch,
                    "announced_at": now,
                    "descendants": [
                        {"pid": d.get("pid"), "cmd": d.get("cmd"), "cwd": d.get("cwd"), "age_s": d.get("age_s")}
                        for d in descendants
                    ],
                }
                _save_blocked_stale_state(blocked_state, fail_soft=True)
            return "skipped", {
                "pane_id": pane_id,
                "pid": agy_pid,
                "status": "skipped",
                "recommended_action": plan["recommended_action"],
                "blockers": plan["blockers"],
                "detected_reason": detected_reason,
                "detail": "drain_grace_announced" if ok else f"drain_warn_failed:{detail}",
            }

    min_execute_budget_s = (
        (15.0 if quiet_recheck > 0 else 1.0)
        if detected_reason in {"quota_reached", "auth_401"}
        else (quiet_recheck + 15.0 if quiet_recheck > 0 else 1.0)
    )
    if remaining_s_fn() < min_execute_budget_s + 10.0:
        return "budget_stop", None

    if require_pure_daemon:
        pre_kill_reason = _pre_kill_drain_blocker(
            herdr_cli,
            pane_id,
            allow_focused=bool(plan.get("allow_focused", False)),
        )
        if pre_kill_reason is not None:
            return "not_eligible", pre_kill_reason

    snapshot_items = [
        {
            "pid": int(d["pid"]),
            "cmd": str(d.get("cmd") or ""),
            "cwd": d.get("cwd"),
            "age_s": float(d.get("age_s") or 0.0),
        }
        for d in descendants
    ]
    pending_map = blocked_state.setdefault("pending_handover", {})
    pending_map[pane_id] = {
        "status": "killing",
        "conversation_id": plan.get("conversation_id"),
        "old_pid": agy_pid,
        "new_pid": None,
        "switch_epoch": current_switch_epoch,
        "target_slot": active_slot,
        "cwd": plan.get("cwd"),
        "stopped_processes": snapshot_items,
        "created_at": now,
    }
    _save_blocked_stale_state(blocked_state)

    def _record_bounce_failed(reason_str: str) -> None:
        pending_map[pane_id]["status"] = "bounce_failed"
        if pending_escalations is not None:
            _escalate_drain_failure_to_nr1(
                pane_id,
                plan.get("tab_label"),
                snapshot_items,
                reason_str,
                plan.get("cwd"),
                blocked_state=blocked_state,
                switch_epoch=current_switch_epoch,
                pending_escalations=pending_escalations,
            )
            _save_blocked_stale_state(blocked_state, fail_soft=True)
            return
        fail_item = _build_drain_failure_item(
            pane_id,
            plan.get("tab_label"),
            snapshot_items,
            reason_str,
            plan.get("cwd"),
        )
        if not _item_already_reported(blocked_state, current_switch_epoch, fail_item):
            _nr1_outbox_enqueue(blocked_state, [fail_item], switch_epoch=current_switch_epoch, now=time.time())
        _save_blocked_stale_state(blocked_state, fail_soft=True)
        _escalate_drain_failure_to_nr1(
            pane_id,
            plan.get("tab_label"),
            snapshot_items,
            reason_str,
            plan.get("cwd"),
            blocked_state=blocked_state,
            switch_epoch=current_switch_epoch,
            pending_escalations=None,
        )

    cleared, stopped_snapshot = _terminate_descendants_safely(proc, agy_pid, verified_descendants=descendants)
    if stopped_snapshot:
        snapshot_items = stopped_snapshot
        pending_map[pane_id]["stopped_processes"] = snapshot_items
    if not cleared:
        _record_bounce_failed("descendants_survived_sigkill")
        return "skipped", {
            "pane_id": pane_id,
            "pid": agy_pid,
            "status": "skipped",
            "recommended_action": plan["recommended_action"],
            "blockers": plan["blockers"],
            "detected_reason": detected_reason,
            "detail": "drain_kill_incomplete",
        }

    settled, settle_reason = _wait_statusline_settle_after_kill(herdr_cli, pane_id)
    if not settled:
        _record_bounce_failed(settle_reason)
        return "skipped", {
            "pane_id": pane_id,
            "pid": agy_pid,
            "status": "skipped",
            "recommended_action": plan["recommended_action"],
            "blockers": plan["blockers"],
            "detected_reason": detected_reason,
            "detail": f"drain_post_kill_{settle_reason}",
        }

    plan_source = "auto_switch" if detected_reason in {"quota_reached", "auth_401"} else None
    try:
        new_plan = plan_bounce(
            adapter,
            pane_id,
            herdr_cli,
            reason=detected_reason,
            allow_focused=False,
            source=plan_source,
            allow_default_model=True,
            allow_large_db=True,
            role_maps=role_maps,
        )
    except Exception as exc:
        _record_bounce_failed(f"replan_failed:{exc}")
        return "skipped", {
            "pane_id": pane_id,
            "pid": agy_pid,
            "status": "error",
            "error": str(exc),
        }

    if new_plan.get("live_blockers") or new_plan["recommended_action"] != "in_place_resume":
        fail_blockers = new_plan.get("live_blockers") or new_plan.get("blockers") or []
        _record_bounce_failed("replan_blocked:" + ",".join(str(b) for b in fail_blockers))
        return "skipped", {
            "pane_id": pane_id,
            "pid": agy_pid,
            "status": "skipped",
            "recommended_action": new_plan["recommended_action"],
            "blockers": fail_blockers,
            "detected_reason": detected_reason,
            "detail": "drain_replan_blocked",
        }

    handover_text = (
        f"Kontowechsel auf {active_slot} abgeschlossen. "
        f"Folgende Hintergrundprozesse wurden dafür sauber beendet: {_format_descendant_summary(snapshot_items)}. "
        "Bitte starte sie neu, falls sie noch gebraucht werden."
    )
    try:
        res = execute_bounce(
            adapter,
            new_plan,
            herdr_cli,
            resume_prompt=True,
            quiet_recheck_s=quiet_recheck,
            wakeup_text=handover_text,
        )
    except Exception as exc:
        _record_bounce_failed(f"execute_bounce_failed:{exc}")
        return "skipped", {"pane_id": pane_id, "pid": agy_pid, "status": "error", "error": str(exc)}

    if res.get("status") == "ok":
        _focused_idle_settled(pane_id, current_switch_epoch, "", is_clean_idle=False, dry_run=False)
        announcements.pop(pane_id, None)
        (blocked_state.get("blocked") or {}).pop(pane_id, None)
        if res.get("wakeup_sent"):
            pending_map.pop(pane_id, None)
        else:
            pending_map[pane_id]["status"] = "handover_pending"
            pending_map[pane_id]["new_pid"] = res.get("new_pid")
        _save_blocked_stale_state(blocked_state, fail_soft=True)
    else:
        _record_bounce_failed(f"bounce_status:{res.get('status')}:{res.get('stage')}")
    return "bounced", {
        "pane_id": pane_id,
        "pid": agy_pid,
        "status": res.get("status"),
        "new_pid": res.get("new_pid"),
        "stage": res.get("stage"),
        "wakeup_status": res.get("wakeup_status"),
        "large_db_warning": bool(new_plan.get("large_db_warning")),
        "drained_processes": len(snapshot_items),
    }


def _run_autoswitch_phase3_bounces(
    adapter: AgyAdapter,
    *,
    current_switch_epoch: float | None,
    dry_run: bool,
    no_bounce: bool,
    max_bounces: int,
    quiet_recheck: float,
    herdr: Any = None,
    healthy_target_available: bool | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if no_bounce:
        return [], {
            "enabled": False,
            "stale_count": 0,
            "executed": 0,
            "skipped_reason": "no_bounce",
            "stopped_reason": None,
        }
    pending_escalations: list[dict[str, Any]] = []
    if not dry_run and max_bounces > 0:
        _flush_pending_handovers_if_any(
            defer_epoch=current_switch_epoch,
            deferred_escalations=pending_escalations,
        )
    if current_switch_epoch is None:
        _flush_and_save_pending_escalations(pending_escalations, switch_epoch=current_switch_epoch)
        return [], {
            "enabled": True,
            "stale_count": 0,
            "executed": 0,
            "skipped_reason": "no_switch_epoch",
            "stopped_reason": None,
        }
    stale_panes = find_stale_panes(proc_root(), current_switch_epoch)
    if not stale_panes:
        _flush_and_save_pending_escalations(pending_escalations, switch_epoch=current_switch_epoch)
        if not dry_run:
            _report_system_board({})
        return [], {
            "enabled": True,
            "stale_count": 0,
            "executed": 0,
            "skipped_reason": None,
            "stopped_reason": None,
        }

    sorted_panes = sorted(stale_panes, key=lambda p: (float(p.get("start_epoch") or 0.0), int(p.get("pid") or 0)))
    bounce_lock_fd = -1
    if not dry_run:
        root = ensure_state()
        try:
            bounce_lock_fd = os.open(
                root / AUTO_SWITCH_BOUNCE_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            try:
                os.fchmod(bounce_lock_fd, 0o600)
            except OSError:
                with contextlib.suppress(OSError):
                    os.close(bounce_lock_fd)
                bounce_lock_fd = -1
                raise
        except OSError as exc:
            raise CliError(f"{AUTO_SWITCH_BOUNCE_LOCK_FILE} nicht sicher zu öffnen: {exc}", 3) from exc
        try:
            fcntl.flock(bounce_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(bounce_lock_fd)
            return [], {
                "enabled": True,
                "stale_count": len(sorted_panes),
                "executed": 0,
                "skipped_reason": "bounce_lock_busy",
                "stopped_reason": None,
            }
        except OSError as exc:
            os.close(bounce_lock_fd)
            raise CliError(f"{AUTO_SWITCH_BOUNCE_LOCK_FILE} nicht sperrbar: {exc}", 3) from exc

    bounces: list[dict[str, Any]] = []
    executed = 0
    stopped_reason: str | None = None
    try:
        herdr_cli = herdr or HerdrCli()
        try:
            panes_by_id = {p["pane_id"]: p for p in herdr_cli.pane_list() if p.get("pane_id")}
        except CliError:
            panes_by_id = {}

        run_started = time.monotonic()

        def _remaining_s() -> float:
            return AUTO_SWITCH_WALLCLOCK_BUDGET_S - (time.monotonic() - run_started)

        role_maps, role_map_error = _load_hugo_role_maps_checked()
        rollen_data = _load_rollen_registry_safe()
        tab_labels: dict[str, str | None] = {}
        candidates: list[tuple[int, int, float, int, dict[str, Any], str, str]] = []
        for stale in sorted_panes:
            pane_id = stale.get("pane_id")
            if not pane_id:
                bounces.append({"pane_id": None, "pid": stale.get("pid"), "status": "skipped", "reason": "missing_pane_id"})
                continue
            if _remaining_s() <= 0:
                stopped_reason = "wallclock_budget_reached"
                break
            pane_info_cand = panes_by_id.get(pane_id)
            cand_tab_id = (pane_info_cand or {}).get("tab_id") or stale.get("tab_id")
            if cand_tab_id and cand_tab_id not in tab_labels:
                try:
                    tab_labels[cand_tab_id] = herdr_cli.tab_label(cand_tab_id)
                except Exception:
                    tab_labels[cand_tab_id] = None
            cand_label = tab_labels.get(cand_tab_id) if cand_tab_id else None
            # Ablöste Alt-Panes werden vor jedem Screen-Lesekopf übersprungen: kein Bounce, kein Drain, keine Eskalation.
            if _is_superseded_pane(pane_id, cand_label, rollen_data=rollen_data):
                bounces.append({
                    "pane_id": pane_id,
                    "pid": stale.get("pid"),
                    "status": "skipped",
                    "reason": "superseded_pane",
                })
                continue
            try:
                screen = herdr_cli.screen_text(pane_id)
            except CliError as exc:
                bounces.append({"pane_id": pane_id, "pid": stale.get("pid"), "status": "error", "error": str(exc)})
                continue
            if quota_reached_evidence(screen):
                priority, detected_reason = 0, "quota_reached"
            elif auth_401_evidence(screen):
                priority, detected_reason = 1, "auth_401"
            else:
                priority, detected_reason = 2, "switch_epoch"
            _cand_stem, cand_profile = resolve_role_profile(cand_label, role_maps=role_maps)
            candidates.append((
                priority,
                role_bounce_priority(cand_profile),
                float(stale.get("start_epoch") or 0.0),
                int(stale.get("pid") or 0),
                stale,
                screen,
                detected_reason,
            ))
        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

        proc = proc_root()
        track_blocked = not dry_run and max_bounces > 0
        blocked_state = _load_blocked_stale_state() if track_blocked else _empty_blocked_stale_state()
        blocked_dirty = False
        reg_block_p3: dict[str, Any] = {}
        quotas_snap_p3: dict[str, Any] | None = None
        eff_healthy_target = False
        if track_blocked:
            try:
                reg_block_p3 = copy.deepcopy(provider_block(load_registry(), adapter))
            except Exception:
                reg_block_p3 = {}
            quotas_snap_p3 = _read_quotas_snapshot_safe()
            if healthy_target_available is False:
                eff_healthy_target = False
            elif healthy_target_available is True:
                eff_healthy_target = True
            else:
                try:
                    q_accounts = (
                        ((quotas_snap_p3 or {}).get("providers") or {}).get(adapter.name) or {}
                    ).get("accounts") or []
                    quarantined_p3 = _active_reactive_quarantined_slots(
                        q_accounts if isinstance(q_accounts, list) else [],
                        adapter.primary_lane,
                    )
                    floors_p3 = _load_dispatcher_lane_floors(adapter.name, adapter.lanes)
                    _, primary_thresh, _, _ = _lane_switch_thresholds(floors_p3, adapter.primary_lane)
                    tok_ok = not disk_token_blockers(adapter, reason="quota_reached")
                    daemon_policy = _load_daemon_policy()
                    if daemon_policy is None:
                        eff_healthy_target = False
                    else:
                        eff_healthy_target, _h_reason = daemon_policy.has_healthy_target_account(
                            reg_block_p3,
                            quotas_snap_p3,
                            provider_name=adapter.name,
                            primary_lane=adapter.primary_lane,
                            primary_switch_threshold=primary_thresh,
                            quarantined_slots=quarantined_p3,
                            quota_max_age_s=QUOTA_MAX_AGE_S,
                            disk_token_healthy=tok_ok,
                        )
                        if (
                            not eff_healthy_target
                            and _h_reason == "target_quota_at_or_below_threshold"
                            and primary_thresh > float(DRAIN_ZERO_THRESHOLD_PCT)
                            and isinstance(q_accounts, list)
                            and not _has_alternative_above_threshold(
                                q_accounts,
                                reg_block_p3.get("active_account"),
                                adapter.primary_lane,
                                primary_thresh,
                                quarantined_p3,
                            )
                        ):
                            eff_healthy_target, _h_reason = daemon_policy.has_healthy_target_account(
                                reg_block_p3,
                                quotas_snap_p3,
                                provider_name=adapter.name,
                                primary_lane=adapter.primary_lane,
                                primary_switch_threshold=float(DRAIN_ZERO_THRESHOLD_PCT),
                                quarantined_slots=quarantined_p3,
                                quota_max_age_s=QUOTA_MAX_AGE_S,
                                disk_token_healthy=tok_ok,
                            )
                except Exception:
                    eff_healthy_target = False
        stale_pane_pids = {
            (str(s["pane_id"]), int(s["pid"]))
            for s in sorted_panes
            if s.get("pane_id") and s.get("pid") is not None
        }
        for _prio, _rprio, _start, _pid, stale, screen, detected_reason in (candidates if stopped_reason is None else ()):
            if not dry_run and max_bounces > 0 and executed >= max_bounces:
                stopped_reason = "max_bounces_reached"
                break
            if _remaining_s() <= 0:
                stopped_reason = "wallclock_budget_reached"
                break
            pane_id = stale["pane_id"]
            pane_info = panes_by_id.get(pane_id)
            allow_focused = False
            focused_settling = False
            expected_focused_screen_sha256: str | None = None
            plan_source = "auto_switch" if detected_reason in {"quota_reached", "auth_401"} else None
            try:
                if pane_info is not None:
                    if pane_info.get("focused") is True:
                        tab_id = pane_info.get("tab_id") or stale.get("tab_id")
                        try:
                            label = herdr_cli.tab_label(tab_id) if tab_id else None
                        except CliError:
                            label = None
                        is_clean_idle = _is_focused_clean_idle(
                            pane_info.get("agent_status"),
                            screen,
                            label,
                            find_active_descendants(proc, int(stale["pid"])),
                            allow_idle_tasks=(detected_reason in {"quota_reached", "auth_401"}),
                        )
                        if not is_clean_idle:
                            _focused_idle_settled(
                                pane_id, current_switch_epoch, "", is_clean_idle=False, dry_run=dry_run
                            )
                            allow_focused = False
                        elif detected_reason in {"quota_reached", "auth_401"}:
                            allow_focused = True
                        else:
                            screen_sha = _screen_sha256(screen)
                            settled, _elapsed = _focused_idle_settled(
                                pane_id, current_switch_epoch, screen_sha, is_clean_idle=True, dry_run=dry_run
                            )
                            allow_focused = settled
                            focused_settling = not settled
                            if allow_focused:
                                expected_focused_screen_sha256 = screen_sha
                    elif pane_info.get("focused") is False and not dry_run:
                        _focused_idle_settled(
                            pane_id, current_switch_epoch, "", is_clean_idle=False, dry_run=False
                        )

                plan = plan_bounce(
                    adapter,
                    pane_id,
                    herdr_cli,
                    reason=detected_reason,
                    allow_focused=allow_focused,
                    expected_focused_screen_sha256=expected_focused_screen_sha256,
                    source=plan_source,
                    allow_default_model=True,
                    allow_large_db=True,
                    role_maps=role_maps,
                )
            except CliError as exc:
                bounces.append({"pane_id": pane_id, "pid": stale.get("pid"), "status": "error", "error": str(exc)})
                continue
            if "focused_screen_changed" in plan["blockers"]:
                if not dry_run:
                    new_clean_idle = (
                        not plan.get("live_blockers")
                        and plan.get("tab_label") is not None
                        and not plan.get("active_descendants")
                        and "active_statusline" not in plan["blockers"]
                    )
                    _focused_idle_settled(
                        pane_id,
                        current_switch_epoch,
                        plan["screen_sha256"] if new_clean_idle else "",
                        is_clean_idle=new_clean_idle,
                        dry_run=False,
                    )
                focused_settling = True
            if dry_run or max_bounces == 0:
                bounces.append({
                    "pane_id": pane_id,
                    "pid": stale.get("pid"),
                    "status": "planned",
                    "recommended_action": plan["recommended_action"],
                    "blockers": plan["blockers"],
                    "large_db_warning": plan["large_db_warning"],
                })
                continue
            if plan.get("live_blockers"):
                # Red S3-2: Live-Blocker als skipped ausweisen, statt execute_bounce fail-closed werfen zu lassen.
                if track_blocked:
                    blocked_dirty = _record_and_maybe_escalate_blocked_pane(
                        blocked_state,
                        pane_id=pane_id,
                        agy_pid=int(stale["pid"]),
                        switch_epoch=current_switch_epoch,
                        tab_label=plan.get("tab_label"),
                        role_profile=plan.get("role_profile"),
                        detected_reason=detected_reason,
                        blockers=list(plan["live_blockers"]) + list(plan.get("blockers") or []),
                        active_descendants=plan.get("active_descendants") or [],
                        cwd=plan.get("cwd"),
                        pane_status=plan.get("pane_status"),
                        pending_escalations=pending_escalations,
                    ) or blocked_dirty
                bounces.append({
                    "pane_id": pane_id,
                    "pid": stale.get("pid"),
                    "status": "skipped",
                    "reason": "live_blockers",
                    "detected_reason": detected_reason,
                    "blockers": plan["live_blockers"],
                    "plan_blockers": plan["blockers"],
                    "active_descendants": plan.get("active_descendants") or [],
                })
                continue
            if plan["recommended_action"] != "in_place_resume":
                blockers_set = set(plan["blockers"])
                fresh_active_turn = plan.get("statusline_active_turn") is not False
                ignored_blockers = {"active_or_hung_descendant"}
                if not fresh_active_turn:
                    ignored_blockers.add("active_statusline")
                other_blockers = sorted(blockers_set - ignored_blockers)
                daemon_policy = _load_daemon_policy()
                if daemon_policy is None:
                    elig = {
                        "allowed": False,
                        "blocking_reasons": ["daemon_policy_unavailable"],
                    }
                else:
                    desc_cls = plan.get("daemon_classification")
                    if not isinstance(desc_cls, dict):
                        desc_cls = daemon_policy.classify_descendants(
                            proc,
                            plan.get("active_descendants") or [],
                            is_protected_fn=_is_protected_descendant,
                        )
                    draft_state = plan["composer_draft"] if "composer_draft" in plan else composer_draft(screen)
                    elig = daemon_policy.evaluate_daemon_bounce_eligibility(
                        reason=detected_reason,
                        pane_status=plan.get("pane_status"),
                        ready_statuses=READY_PANE_STATUSES,
                        composer_draft_state=draft_state,
                        statusline_active_turn_flag=fresh_active_turn,
                        descendants_classification=desc_cls,
                        healthy_target_available=eff_healthy_target,
                        allow_daemon_bounce=False,
                        other_blockers=other_blockers,
                    )
                drain_eligible_blockers = (
                    track_blocked
                    and not focused_settling
                    and "active_or_hung_descendant" in blockers_set
                    and bool(elig["allowed"])
                )
                extra_detail: str | None = None
                if drain_eligible_blockers:
                    outcome, payload = _attempt_drain_bounce(
                        adapter,
                        herdr_cli=herdr_cli,
                        proc=proc,
                        pane_id=pane_id,
                        stale=stale,
                        plan=plan,
                        screen=screen,
                        detected_reason=detected_reason,
                        current_switch_epoch=current_switch_epoch,
                        quiet_recheck=quiet_recheck,
                        role_maps=role_maps,
                        blocked_state=blocked_state,
                        remaining_s_fn=_remaining_s,
                        reg_block=reg_block_p3,
                        quotas_snap=quotas_snap_p3,
                        pending_escalations=pending_escalations,
                        require_pure_daemon=True,
                    )
                    if outcome == "budget_stop":
                        stopped_reason = "wallclock_budget_reached"
                        break
                    if outcome == "bounced" and isinstance(payload, dict):
                        executed += 1
                        bounces.append(payload)
                        continue
                    if outcome == "skipped" and isinstance(payload, dict):
                        bounces.append(payload)
                        continue
                    if outcome == "not_eligible" and isinstance(payload, str):
                        extra_detail = payload
                elif track_blocked and not focused_settling and "active_or_hung_descendant" in blockers_set:
                    extra_detail = ",".join(elig.get("blocking_reasons") or []) or None
                if track_blocked and not focused_settling:
                    blocked_dirty = _record_and_maybe_escalate_blocked_pane(
                        blocked_state,
                        pane_id=pane_id,
                        agy_pid=int(stale["pid"]),
                        switch_epoch=current_switch_epoch,
                        tab_label=plan.get("tab_label"),
                        role_profile=plan.get("role_profile"),
                        detected_reason=detected_reason,
                        blockers=list(plan["blockers"]),
                        active_descendants=plan.get("active_descendants") or [],
                        cwd=plan.get("cwd"),
                        extra_detail=extra_detail,
                        pane_status=plan.get("pane_status"),
                        pending_escalations=pending_escalations,
                    ) or blocked_dirty
                skip_entry: dict[str, Any] = {
                    "pane_id": pane_id,
                    "pid": stale.get("pid"),
                    "status": "skipped",
                    "recommended_action": plan["recommended_action"],
                    "detected_reason": detected_reason,
                    "blockers": plan["blockers"],
                    "active_descendants": plan.get("active_descendants") or [],
                }
                if focused_settling:
                    skip_entry["detail"] = "focused_idle_settling"
                elif extra_detail:
                    skip_entry["detail"] = extra_detail
                bounces.append(skip_entry)
                continue
            # Ein Bounce braucht die Ruhephase plus Start-/Resume-Frist; ohne dieses Restbudget läuft er nicht an.
            min_execute_budget_s = (
                (15.0 if quiet_recheck > 0 else 1.0)
                if detected_reason in {"quota_reached", "auth_401"}
                else (quiet_recheck + 15.0 if quiet_recheck > 0 else 1.0)
            )
            if _remaining_s() < min_execute_budget_s:
                stopped_reason = "wallclock_budget_reached"
                break
            try:
                res = execute_bounce(
                    adapter,
                    plan,
                    herdr_cli,
                    resume_prompt=(detected_reason in {"quota_reached", "auth_401"} or bool(plan.get("timer_only_bounce"))),
                    quiet_recheck_s=quiet_recheck,
                )
            except CliError as exc:
                if "focused_screen_changed" in str(exc):
                    bounces.append({
                        "pane_id": pane_id,
                        "pid": stale.get("pid"),
                        "status": "skipped",
                        "reason": "focused_screen_changed",
                        "detail": "focused_idle_settling",
                    })
                    continue
                bounces.append({"pane_id": pane_id, "pid": stale.get("pid"), "status": "error", "error": str(exc)})
                continue
            if res.get("status") == "ok":
                _focused_idle_settled(pane_id, current_switch_epoch, "", is_clean_idle=False, dry_run=False)
                if track_blocked:
                    if (blocked_state.get("blocked") or {}).pop(pane_id, None) is not None:
                        blocked_dirty = True
                    if (blocked_state.get("drain_announcements") or {}).pop(pane_id, None) is not None:
                        blocked_dirty = True
            executed += 1
            bounces.append({
                "pane_id": pane_id,
                "pid": stale.get("pid"),
                "status": res.get("status"),
                "new_pid": res.get("new_pid"),
                "stage": res.get("stage"),
                "wakeup_status": res.get("wakeup_status"),
                "large_db_warning": bool(plan.get("large_db_warning")),
            })
        if track_blocked:
            _sent_ok, esc_dirty = _flush_blocked_escalation_digest(
                blocked_state,
                pending_escalations,
                switch_epoch=current_switch_epoch,
            )
            if esc_dirty:
                blocked_dirty = True
            for section in ("blocked", "drain_announcements"):
                sec_map = blocked_state.get(section) or {}
                for pid_key, info in list(sec_map.items()):
                    if not isinstance(info, dict):
                        sec_map.pop(pid_key, None)
                        blocked_dirty = True
                        continue
                    pair = (pid_key, info.get("agy_pid"))
                    if pair not in stale_pane_pids:
                        sec_map.pop(pid_key, None)
                        blocked_dirty = True
            if _prune_escalated_epochs(blocked_state, keep_epoch=current_switch_epoch):
                blocked_dirty = True
            if blocked_dirty:
                _save_blocked_stale_state(blocked_state, fail_soft=True)
            _report_system_board(blocked_state)
    finally:
        if bounce_lock_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(bounce_lock_fd)

    summary: dict[str, Any] = {
        "enabled": True,
        "stale_count": len(sorted_panes),
        "executed": executed,
        "skipped_reason": None,
        "stopped_reason": stopped_reason,
    }
    if role_map_error is not None:
        summary["role_map_error"] = role_map_error
    return bounces, summary


def _summarize_skipped_bounces(bounces: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    urgent_skips = 0
    for entry in bounces:
        if entry.get("status") != "skipped":
            continue
        if entry.get("detected_reason") in {"quota_reached", "auth_401"}:
            urgent_skips += 1
        blockers = entry.get("blockers")
        if isinstance(blockers, list) and blockers:
            label = str(blockers[0])
            if label.startswith("Pane nicht bereit"):
                label = "pane_busy"
            elif label.startswith("Composer enthält Entwurf"):
                label = "composer_draft"
        else:
            label = str(entry.get("detail") or entry.get("reason") or "skipped")
        counts[label] = counts.get(label, 0) + 1
    if not counts:
        return ""
    parts = [f"{cnt}x {reason}" for reason, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    if urgent_skips > 0:
        parts.append(f"davon {urgent_skips}x dringend")
    return " (übersprungen: " + ", ".join(parts) + ")"


def _format_autoswitch_result(result: dict[str, Any], as_json: bool) -> str:
    if as_json:
        return json.dumps(result, indent=2, ensure_ascii=False)
    decision = result["decision"]
    if decision in {"switched", "dry_run_would_switch"}:
        prefix = "Dry-Run Wechselkandidat" if decision == "dry_run_would_switch" else "Konto gewechselt"
        base = (
            f"{prefix}: {result['previous_account'] or '-'} -> {result['target_slot']} "
            f"(Grund: {result['trigger_reason']})."
        )
        if result.get("quota_sync_error"):
            base += f" Quota-Sync fehlgeschlagen: {result['quota_sync_error']}"
    elif decision == "cooldown_active":
        base = (
            f"Wechsel {result['active_account'] or '-'} -> {result['target_slot']} im Cooldown "
            f"({result['cooldown_remaining_s']} s verbleibend)."
        )
    else:
        base = f"Auto-Switch: {decision} (aktiv: {result['active_account'] or '-'})."
    bsum = result["bounce_summary"]
    if bsum["executed"] or bsum["stale_count"]:
        skipped_note = _summarize_skipped_bounces(result.get("bounces") or []) if bsum["executed"] < bsum["stale_count"] else ""
        return f"{base} Bounces: {bsum['executed']}/{bsum['stale_count']}{skipped_note}."
    return base


def _finite_pct(value: Any) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _pct_delta(before: int | float | None, after: int | float | None) -> int | float | None:
    if before is None or after is None:
        return None
    diff = before - after
    if isinstance(before, int) and isinstance(after, int):
        return diff
    return round(float(diff), 3)


def _measure_post_bounce_slot_pcts(
    adapter: AgyAdapter,
    slot_id: str | None,
) -> tuple[int | float | None, int | float | None, bool]:
    if not slot_id:
        return None, None, False
    try:
        probe = probe_slot(adapter, slot_id)
    except Exception as exc:
        print(f"llm-account: Warnung: Post-Bounce-Probe für {slot_id} fehlgeschlagen: {exc}", file=sys.stderr)
        return None, None, False
    if not isinstance(probe, dict) or probe.get("auth_state") != AUTH_OK:
        return None, None, False
    lanes = probe.get("lanes")
    lane_data = lanes.get(adapter.primary_lane) if isinstance(lanes, dict) else None
    if not isinstance(lane_data, dict):
        return None, None, False
    w_after = _finite_pct(lane_data.get("weekly_pct"))
    h_after = _finite_pct(lane_data.get("five_hour_pct"))
    return w_after, h_after, (w_after is not None or h_after is not None)


def _ensure_safe_dir_0700(directory: Path) -> None:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise OSError(f"Unsicheres Zielverzeichnis für Delta-Log: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise OSError(f"Unsicheres Zielverzeichnis für Delta-Log: {directory}")
    os.chmod(directory, 0o700)


def _append_jsonl_locked(path: Path, record: dict[str, Any]) -> None:
    _ensure_safe_dir_0700(path.parent)
    payload = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Delta-Log ist keine reguläre Datei: {path}")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        orig_size = os.fstat(fd).st_size
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError("Kurzer/leerer Schreibvorgang beim Delta-Log")
                written += chunk
            os.fsync(fd)
        except Exception:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, orig_size)
            raise
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _record_auto_switch_delta(
    adapter: AgyAdapter,
    *,
    from_slot: str | None,
    to_slot: str | None,
    reason: str | None,
    old_weekly_before: int | float | None,
    old_five_hour_before: int | float | None,
    stale_sessions_bounced: int,
    t_switch_start: float,
    started_at_utc: str,
    deltas_path: Path | None = None,
) -> None:
    try:
        old_weekly_after, old_five_hour_after, post_bounce_measured = _measure_post_bounce_slot_pcts(
            adapter, from_slot
        )
        completed_at_utc = utc_iso()
        total_duration_seconds = round(max(0.0, time.monotonic() - t_switch_start), 3)
        record = {
            "schema": "agy-account-switch-delta-v1",
            "ts_utc": completed_at_utc,
            "started_at_utc": started_at_utc,
            "completed_at_utc": completed_at_utc,
            "provider": adapter.name,
            "from_slot": from_slot,
            "to_slot": to_slot,
            "reason": reason,
            "threshold_pct": DRAIN_ZERO_THRESHOLD_PCT,
            "old_weekly_pct_before": old_weekly_before,
            "old_five_hour_pct_before": old_five_hour_before,
            "old_weekly_pct_after": old_weekly_after,
            "old_five_hour_pct_after": old_five_hour_after,
            "weekly_delta_pct": _pct_delta(old_weekly_before, old_weekly_after),
            "five_hour_delta_pct": _pct_delta(old_five_hour_before, old_five_hour_after),
            "stale_sessions_bounced": stale_sessions_bounced,
            "total_duration_seconds": total_duration_seconds,
            "post_bounce_measured": post_bounce_measured,
        }
        _append_jsonl_locked(deltas_path or switch_deltas_file(), record)
    except Exception as exc:
        print(f"llm-account: Warnung: Delta-Log konnte nicht geschrieben werden: {exc}", file=sys.stderr)


def _detect_fresh_active_quota_reached(
    root: Path,
    switch_epoch: float | None,
    herdr: Any = None,
) -> list[str]:
    """Prüft frische (nach switch_epoch gestartete) AGY-Panes auf primäre Kontosperren auf dem Schirm."""
    if switch_epoch is None:
        return []
    fresh = [r for r in scan_agy_processes(root) if r["start_epoch"] >= switch_epoch and r.get("pane_id")]
    if not fresh:
        return []
    herdr_cli = herdr or HerdrCli()
    matched: list[str] = []
    for rec in fresh:
        pane_id = rec["pane_id"]
        try:
            screen = herdr_cli.screen_text(pane_id)
        except CliError:
            continue
        if not primary_quota_reached_evidence(screen):
            continue
        # Nur bei Treffer (best-effort): Ein `[abgelöst]`-Alt-Screen meldet eine alte Kontosperre des Vorgängers.
        if _fresh_tab_label_is_superseded(herdr_cli, pane_id, rec.get("tab_id")):
            continue
        matched.append(pane_id)
    return matched


def _fresh_tab_label_is_superseded(herdr_cli: Any, pane_id: str, proc_tab_id: str | None) -> bool:
    """True nur bei einem lesbaren `[abgelöst]`-Tab; jeder Lesefehler blockt die frische Pane nicht."""
    tab_id = proc_tab_id
    try:
        if not tab_id:
            pane = next((p for p in herdr_cli.pane_list() if p.get("pane_id") == pane_id), None)
            tab_id = (pane or {}).get("tab_id")
        if not tab_id:
            return False
        label = herdr_cli.tab_label(tab_id)
    except Exception:
        return False
    return _is_superseded_pane(pane_id, label, rollen_data={})


def _active_lane_pcts(
    accounts: list[dict[str, Any]],
    active_slot: str | None,
    lane: str,
) -> tuple[int | float | None, int | float | None]:
    acc = next((a for a in accounts if isinstance(a, dict) and a.get("id") == active_slot), None)
    if acc is None:
        return None, None
    lanes = acc.get("lanes")
    lane_data = lanes.get(lane) if isinstance(lanes, dict) else None
    if not isinstance(lane_data, dict):
        return None, None
    wk = _finite_pct(lane_data.get("weekly_pct"))
    fh = _effective_five_hour_pct(lane_data)
    return wk, fh


def cmd_auto_switch(
    adapter: AgyAdapter,
    *,
    as_json: bool = False,
    dry_run: bool = False,
    max_quota_age: float = 180,
    cooldown: float = 300,
    force_probe: bool = False,
    reactive_exhausted: bool = False,
    no_bounce: bool = False,
    max_bounces: int = 2,
    quiet_recheck: float = QUIET_RECHECK_S,
    herdr: Any = None,
    deltas_path: Path | None = None,
) -> str:
    max_quota_age, cooldown, max_bounces, quiet_recheck = _validate_auto_switch_args(
        max_quota_age, cooldown, max_bounces, quiet_recheck
    )

    # Phase 1: Cache-Fast-Path + S1-1 Live-Verify vor echtem Switch
    with switch_lock():
        heal_res = heal_preview(adapter) if dry_run else heal_locked(adapter)
        if heal_res == "unreadable":
            raise CliError("Live-Token ist nicht lesbar; Auto-Switch abgebrochen.", 3)
        phase1_block = copy.deepcopy(provider_block(load_registry(), adapter))

    now = time.time()
    cached_snap = _read_quotas_snapshot_safe()
    cache_ok, cache_age = _cache_snapshot_matches_block(cached_snap, adapter, phase1_block, now, max_quota_age)

    fresh_quota_panes: list[str] = []
    if (
        not reactive_exhausted
        and not no_bounce
        and phase1_block.get("switch_epoch") is not None
        and (herdr is not None or proc_root() == Path(DEFAULT_PROC_ROOT))
    ):
        fresh_quota_panes = _detect_fresh_active_quota_reached(
            proc_root(),
            phase1_block.get("switch_epoch"),
            herdr=herdr,
        )

    sibling_lanes = tuple(lane for lane in adapter.lanes if lane != adapter.primary_lane)
    dispatcher_floors = _load_dispatcher_lane_floors(adapter.name, adapter.lanes)

    needs_live_probe = force_probe or reactive_exhausted or bool(fresh_quota_panes) or not cache_ok
    if not needs_live_probe and cached_snap is not None:
        cached_accounts = cached_snap["providers"][adapter.name]["accounts"]
        prelim_quarantined = _active_reactive_quarantined_slots(cached_accounts, adapter.primary_lane)
        prelim = _evaluate_auto_switch_decision(
            cached_accounts,
            phase1_block.get("active_account"),
            adapter.primary_lane,
            reactive_exhausted=False,
            quarantined_slots=prelim_quarantined,
            sibling_lanes=sibling_lanes,
            dispatcher_floors=dispatcher_floors,
            preferred_slot=phase1_block.get("preferred_account"),
        )
        if prelim["action"] != "stay_healthy":
            needs_live_probe = True
        elif cache_age > LOW_QUOTA_MAX_CACHE_AGE_S:
            _, prelim_switch, _, _ = _lane_switch_thresholds(dispatcher_floors, adapter.primary_lane)
            low_weekly_probe = max(float(LOW_WEEKLY_LIVE_PROBE_PCT), prelim_switch + 2.0)
            low_5h_probe = max(float(LOW_QUOTA_LIVE_PROBE_PCT), prelim_switch + 2.0)
            if (
                (prelim.get("active_five_hour_pct") is not None and prelim["active_five_hour_pct"] <= low_5h_probe)
                or (prelim.get("active_weekly_pct") is not None and prelim["active_weekly_pct"] <= low_weekly_probe)
                or any(
                    (sw is not None and sw <= LOW_WEEKLY_LIVE_PROBE_PCT)
                    or (sh is not None and sh <= LOW_QUOTA_LIVE_PROBE_PCT)
                    for sl in sibling_lanes
                    for sw, sh in (_active_lane_pcts(cached_accounts, phase1_block.get("active_account"), sl),)
                )
            ):
                needs_live_probe = True
        if not needs_live_probe and not no_bounce and cache_age > AUTO_SWITCH_STALE_CACHE_MAX_AGE_S:
            if find_stale_panes(proc_root(), phase1_block.get("switch_epoch")):
                needs_live_probe = True

    probe_used = False
    if needs_live_probe:
        probe_used = True
        snapshot = fetch_provider_status(adapter, write_quotas=not dry_run, heal=not dry_run)
        if snapshot.get("registry_changed"):
            res = {
                "provider": adapter.name,
                "decision": "skipped_registry_changed",
                "dry_run": dry_run,
                "probe_used": True,
                "active_account": phase1_block.get("active_account"),
                "previous_account": phase1_block.get("active_account"),
                "target_slot": None,
                "trigger_reason": None,
                "switch_epoch": phase1_block.get("switch_epoch"),
                "cooldown_remaining_s": 0.0,
                "quota_sync_error": None,
                "bounces": [],
                "bounce_summary": {
                    "enabled": not no_bounce,
                    "stale_count": 0,
                    "executed": 0,
                    "skipped_reason": "registry_changed",
                    "stopped_reason": None,
                },
            }
            return _format_autoswitch_result(res, as_json)
    else:
        snapshot = cached_snap  # type: ignore[assignment]

    # Phase 2: DRAIN-TO-ZERO + FEFO-Rückwechsel unter switch_lock()
    decision: str
    target_slot: str | None = None
    trigger_reason: str | None = None
    cooldown_remaining_s = 0.0
    previous_account = phase1_block.get("active_account")
    active_account = previous_account
    current_switch_epoch = phase1_block.get("switch_epoch")
    skip_phase3 = False
    skip_phase3_reason = "registry_changed"
    quota_sync_error: str | None = None
    quarantine_error: str | None = None
    t_switch_start: float | None = None
    started_at_utc: str | None = None
    old_weekly_before: int | float | None = None
    old_five_hour_before: int | float | None = None

    cache_recheck_pending = not probe_used
    while True:
        stale_cache = False
        with switch_lock():
            phase2_heal = heal_preview(adapter) if dry_run else heal_locked(adapter)
            if phase2_heal == "unreadable":
                raise CliError("Live-Token ist nicht lesbar; Auto-Switch abgebrochen.", 3)
            block = provider_block(load_registry(), adapter)
            if (
                block.get("active_account") != phase1_block.get("active_account")
                or block.get("switch_epoch") != phase1_block.get("switch_epoch")
                or _active_slot_ids(block) != _active_slot_ids(phase1_block)
            ):
                decision = "skipped_registry_changed"
                active_account = block.get("active_account")
                current_switch_epoch = block.get("switch_epoch")
                skip_phase3 = True
            elif cache_recheck_pending:
                # Der Cache-Snapshot kann während des Wartens auf das Lock das Alterslimit überschritten
                # haben; dann entscheidet der Lauf einmalig auf frischem Live-Stand statt auf altem Cache.
                cache_ok_now, _ = _cache_snapshot_matches_block(snapshot, adapter, block, time.time(), max_quota_age)
                cache_recheck_pending = False
                stale_cache = not cache_ok_now
            if not stale_cache:
                accounts_now = snapshot["providers"][adapter.name]["accounts"]
                quarantined_slots = _active_reactive_quarantined_slots(accounts_now, adapter.primary_lane)
                eff_reactive = reactive_exhausted
                if (
                    not eff_reactive
                    and fresh_quota_panes
                    and heal_res not in {"clobber_recovered", "would_recover_clobber"}
                    and snapshot.get("heal") not in {"clobber_recovered", "would_recover_clobber"}
                    and phase2_heal not in {"clobber_recovered", "would_recover_clobber"}
                ):
                    live_w, live_h = _active_lane_pcts(
                        accounts_now,
                        block.get("active_account"),
                        adapter.primary_lane,
                    )
                    # Bei drohendem Stopp (Weekly ODER 5h <= 15 %) sofort reaktiv umschalten;
                    # FEFO-Ping-Pong wird über _reactive_quarantine verhindert.
                    if (
                        (live_w is not None and live_w <= LOW_QUOTA_LIVE_PROBE_PCT)
                        or (live_h is not None and live_h <= LOW_QUOTA_LIVE_PROBE_PCT)
                    ):
                        eff_reactive = True
                eval_res = _evaluate_auto_switch_decision(
                    accounts_now,
                    block.get("active_account"),
                    adapter.primary_lane,
                    reactive_exhausted=eff_reactive,
                    quarantined_slots=quarantined_slots,
                    sibling_lanes=sibling_lanes,
                    dispatcher_floors=dispatcher_floors,
                    preferred_slot=block.get("preferred_account"),
                )
                trigger_reason = eval_res["trigger_reason"]
                if eval_res["action"] != "switch":
                    decision = eval_res["action"]
                else:
                    target_slot = eval_res["target_slot"]
                    validate_slot(target_slot or "")
                    last_switch = float(block.get("switch_epoch") or 0.0)
                    elapsed = (time.time() - last_switch) if last_switch > 0 else float("inf")
                    eff_cooldown = (
                        min(cooldown, EMERGENCY_COOLDOWN_S)
                        if (_is_emergency_trigger_reason(trigger_reason) and target_slot not in quarantined_slots)
                        else cooldown
                    )
                    if eff_cooldown > 0 and last_switch > 0 and elapsed < eff_cooldown:
                        decision = "cooldown_active"
                        cooldown_remaining_s = round(max(0.0, eff_cooldown - elapsed), 1)
                    elif dry_run:
                        decision = "dry_run_would_switch"
                    else:
                        t_switch_start = time.monotonic()
                        started_at_utc = utc_iso()
                        old_weekly_before = _finite_pct(eval_res.get("active_weekly_pct"))
                        old_five_hour_before = _finite_pct(eval_res.get("active_five_hour_pct"))
                        old_acc_snap = next(
                            (a for a in accounts_now if isinstance(a, dict) and a.get("id") == block.get("active_account")),
                            None,
                        )
                        old_lane_snap = ((old_acc_snap or {}).get("lanes") or {}).get(adapter.primary_lane) or {}
                        info = _switch_slot_locked(adapter, target_slot)  # type: ignore[arg-type]
                        previous_account = info["previous"]
                        active_account = target_slot
                        current_switch_epoch = info["switch_epoch"]
                        if trigger_reason == "reactive_quota_reached":
                            try:
                                _record_reactive_quarantine(
                                    previous_account,
                                    weekly_pct=old_weekly_before,
                                    five_hour_pct=old_five_hour_before,
                                    weekly_reset=old_lane_snap.get("weekly_reset"),
                                    five_hour_reset=old_lane_snap.get("five_hour_reset"),
                                )
                            except (OSError, CliError) as exc:
                                quarantine_error = str(exc)
                                print(
                                    f"llm-account: Warnung: Reaktiv-Quarantäne konnte nicht gespeichert werden: {exc}",
                                    file=sys.stderr,
                                )
                        # Der Wechsel selbst ist verbindlich; ein scheiternder Quota-Sync macht ihn nicht
                        # rückgängig, wird aber gemeldet und hebt die Bounces dieses Laufs auf.
                        try:
                            _sync_quotas_after_switch(
                                adapter,
                                snapshot,
                                target_slot=target_slot,  # type: ignore[arg-type]
                                switch_epoch=current_switch_epoch,
                                heal_result=info["heal"],
                            )
                        except (OSError, CliError) as exc:
                            quota_sync_error = str(exc)
                            skip_phase3 = True
                            skip_phase3_reason = "quota_sync_failed"
                        log_event(
                            "auto_switch",
                            provider=adapter.name,
                            from_slot=previous_account,
                            to_slot=target_slot,
                            reason=trigger_reason,
                            active_weekly_pct=eval_res["active_weekly_pct"],
                            active_five_hour_pct=eval_res["active_five_hour_pct"],
                            target_weekly_pct=eval_res["target_weekly_pct"],
                            target_five_hour_pct=eval_res["target_five_hour_pct"],
                            switch_epoch=current_switch_epoch,
                            caches_removed=info["caches_removed"],
                        )
                        decision = "switched"
        if not stale_cache:
            break
        snapshot = fetch_provider_status(adapter, write_quotas=not dry_run, heal=not dry_run)
        if snapshot.get("registry_changed"):
            res = {
                "provider": adapter.name,
                "decision": "skipped_registry_changed",
                "dry_run": dry_run,
                "probe_used": True,
                "active_account": phase1_block.get("active_account"),
                "previous_account": phase1_block.get("active_account"),
                "target_slot": None,
                "trigger_reason": None,
                "switch_epoch": phase1_block.get("switch_epoch"),
                "cooldown_remaining_s": 0.0,
                "quota_sync_error": None,
                "bounces": [],
                "bounce_summary": {
                    "enabled": not no_bounce,
                    "stale_count": 0,
                    "executed": 0,
                    "skipped_reason": "registry_changed",
                    "stopped_reason": None,
                },
            }
            return _format_autoswitch_result(res, as_json)
        probe_used = True

    # Phase 3: Opportunistischer 7-Bedingungen-Warm-Bounce (außerhalb switch_lock())
    if skip_phase3:
        bounces: list[dict[str, Any]] = []
        bounce_summary = {
            "enabled": not no_bounce,
            "stale_count": 0,
            "executed": 0,
            "skipped_reason": skip_phase3_reason,
            "stopped_reason": None,
        }
    else:
        phase3_healthy_target = (
            False
            if (
                decision in {"all_slots_exhausted", "no_better_slot", "skipped_registry_changed"}
                or quota_sync_error is not None
            )
            else None
        )
        bounces, bounce_summary = _run_autoswitch_phase3_bounces(
            adapter,
            current_switch_epoch=current_switch_epoch,
            dry_run=dry_run,
            no_bounce=no_bounce,
            max_bounces=max_bounces,
            quiet_recheck=quiet_recheck,
            herdr=herdr,
            healthy_target_available=phase3_healthy_target,
        )

    if decision == "switched" and not dry_run and t_switch_start is not None and started_at_utc is not None:
        _record_auto_switch_delta(
            adapter,
            from_slot=previous_account,
            to_slot=target_slot,
            reason=trigger_reason,
            old_weekly_before=old_weekly_before,
            old_five_hour_before=old_five_hour_before,
            stale_sessions_bounced=sum(1 for b in bounces if b.get("status") == "ok"),
            t_switch_start=t_switch_start,
            started_at_utc=started_at_utc,
            deltas_path=deltas_path,
        )

    if not dry_run:
        _prune_provider_logs_safe(adapter)

    # Geister in `blocked` einmal je Lauf entfernen, ganz am Ende: So zählt die Laufzeit nicht ins Wechsel-Delta.
    if not dry_run and not no_bounce and (herdr is not None or proc_root() == Path(DEFAULT_PROC_ROOT)):
        _prune_ghost_blocked_entries_safe(herdr)

    result = {
        "provider": adapter.name,
        "decision": decision,
        "dry_run": dry_run,
        "probe_used": probe_used,
        "active_account": active_account,
        "previous_account": previous_account,
        "target_slot": target_slot,
        "trigger_reason": trigger_reason,
        "switch_epoch": current_switch_epoch,
        "cooldown_remaining_s": cooldown_remaining_s,
        "quota_sync_error": quota_sync_error,
        "quarantine_error": quarantine_error,
        "bounces": bounces,
        "bounce_summary": bounce_summary,
    }
    return _format_autoswitch_result(result, as_json)


def _format_timer_num(value: int | float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def autoswitch_timer_units(
    adapter: AgyAdapter,
    *,
    interval: int,
    max_quota_age: float,
    cooldown: float,
    max_bounces: int,
) -> dict[str, str]:
    base = f"llm-account-{adapter.name}-autoswitch"
    accuracy_s = 1 if interval <= 30 else 5
    timer_unit = (
        "[Unit]\n"
        f"Description=llm-account: Autonomer Kontowechsel-Takt für {adapter.name} (ohne inotify)\n\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        "OnActiveSec=30s\n"
        f"OnUnitActiveSec={interval}s\n"
        f"AccuracySec={accuracy_s}s\n"
        f"Unit={base}.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    service_unit = (
        "[Unit]\n"
        "Description=Autonomer AGY-Kontowechsel bei Drain-to-Zero oder FEFO-Rueckwechsel\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "Slice=herdr-control.slice\n"
        "TimeoutStartSec=300\n"
        f"ExecStart=%h/.local/bin/llm-account auto-switch {adapter.name} "
        f"--max-quota-age {_format_timer_num(max_quota_age)} "
        f"--cooldown {_format_timer_num(cooldown)} "
        f"--max-bounces {max_bounces}\n"
    )
    return {f"{base}.timer": timer_unit, f"{base}.service": service_unit}


def cmd_install_autoswitch_timer(
    adapter: AgyAdapter,
    *,
    interval: int = 60,
    max_quota_age: float = 180,
    cooldown: float = 300,
    max_bounces: int = 2,
    unit_dir: str | None = None,
    activate: bool = True,
    as_json: bool = False,
) -> str:
    interval = int(_validate_finite_range("--interval", interval, AUTOSWITCH_TIMER_MIN_INTERVAL, AUTOSWITCH_TIMER_MAX_INTERVAL, integer=True))
    max_quota_age, cooldown, max_bounces, _ = _validate_auto_switch_args(
        max_quota_age, cooldown, max_bounces, QUIET_RECHECK_S
    )
    target = Path(unit_dir or DEFAULT_UNIT_DIR).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    limit = inotify_instance_limit()
    units = autoswitch_timer_units(
        adapter,
        interval=interval,
        max_quota_age=max_quota_age,
        cooldown=cooldown,
        max_bounces=max_bounces,
    )
    for name, content in units.items():
        atomic_write(target / name, content.encode("utf-8"), mode=0o644)

    timer_name = f"llm-account-{adapter.name}-autoswitch.timer"
    service_name = f"llm-account-{adapter.name}-autoswitch.service"
    timer_link = _ensure_timer_wants_link(target, timer_name)
    activated, systemctl_error, activation_command = _activate_systemd_timer(
        target, service_name, timer_name, activate
    )
    warning = _inotify_warning(limit)
    result = {
        "provider": adapter.name,
        "timer": str(target / timer_name),
        "service": str(target / service_name),
        "interval_seconds": interval,
        "max_quota_age": max_quota_age,
        "cooldown": cooldown,
        "max_bounces": max_bounces,
        "unit_dir": str(target),
        "timer_wants_link": timer_link,
        "activated": activated,
        "systemctl_error": systemctl_error,
        "activation_command": activation_command,
        "inotify_max_user_instances": limit,
        "inotify_warning": warning,
    }
    return _format_timer_result(result, target=target, interval=interval, activate=activate, as_json=as_json)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llm-account", description="Kontowechsel für LLM-Provider (N >= 1).")
    sub = parser.add_subparsers(dest="verb", required=True)

    p = sub.add_parser("save", help="Live-Konto in einen Slot sichern")
    p.add_argument("provider")
    p.add_argument("slot")
    p.add_argument("--label")

    p = sub.add_parser("login", help="Neues Konto isoliert anmelden (aktives Konto bleibt)")
    p.add_argument("provider")
    p.add_argument("slot")
    p.add_argument("--label")

    p = sub.add_parser("use", help="Slot als aktives Konto aktivieren")
    p.add_argument("provider")
    p.add_argument("slot")

    p = sub.add_parser("prefer", help="Konto bevorzugen, solange es Guthaben hat (ohne Slot: Automatik)")
    p.add_argument("provider")
    p.add_argument("slot", nargs="?")

    p = sub.add_parser("retire", help="Slot aus der Rotation nehmen")
    p.add_argument("provider")
    p.add_argument("slot")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("heal", help="Live-Token gegen Clobbering prüfen und reparieren")
    p.add_argument("provider")

    p = sub.add_parser("status", help="Quotas aller aktiven Slots abfragen")
    p.add_argument("provider", nargs="?", default="agy")
    p.add_argument("--json", action="store_true")
    p.add_argument("--write-quotas", action="store_true")

    p = sub.add_parser("stale-panes", help="agy-Prozesse vor dem letzten Wechsel auflisten")
    p.add_argument("provider")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("install-watcher", help="systemd-user-Wächter-Units schreiben (nicht aktivieren)")
    p.add_argument("provider")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--unit-dir")

    p = sub.add_parser("install-heal-timer", help="inotify-freien Heal-Timer schreiben und aktivieren")
    p.add_argument("provider")
    p.add_argument("--interval", type=int, default=30, help="Takt in Sekunden (5 bis 3600)")
    p.add_argument("--systemd-dir", dest="systemd_dir", help="Zielverzeichnis der Units")
    p.add_argument("--no-systemctl", action="store_true", help="nur Units schreiben, systemctl nicht aufrufen")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("auto-switch", help="Autonomer Kontowechsel (DRAIN-TO-ZERO + FEFO-Rückwechsel)")
    p.add_argument("provider", nargs="?", default="agy")
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--max-quota-age", type=float, default=180)
    p.add_argument("--cooldown", type=float, default=300)
    p.add_argument("--force-probe", action="store_true")
    p.add_argument("--reactive-exhausted", action="store_true")
    p.add_argument("--no-bounce", action="store_true")
    p.add_argument("--max-bounces", type=int, default=2)
    p.add_argument("--quiet-recheck", type=float, default=QUIET_RECHECK_S)

    p = sub.add_parser("install-autoswitch-timer", help="inotify-freien Auto-Switch-Timer schreiben und aktivieren")
    p.add_argument("provider", nargs="?", default="agy")
    p.add_argument("--interval", type=int, default=60, help="Takt in Sekunden (15 bis 3600)")
    p.add_argument("--max-quota-age", type=float, default=180)
    p.add_argument("--cooldown", type=float, default=300)
    p.add_argument("--max-bounces", type=int, default=2)
    p.add_argument("--systemd-dir", dest="systemd_dir", help="Zielverzeichnis der Units")
    p.add_argument("--no-systemctl", action="store_true", help="nur Units schreiben, systemctl nicht aufrufen")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("bounce-stale", help="In-Place-Warm-Bounce einer Pane mit veraltetem agy-Prozess")
    p.add_argument("provider")
    p.add_argument("pane_id")
    p.add_argument("--dry-run", action="store_true", help="nur Plan als JSON ausgeben, nichts verändern")
    p.add_argument("--yes", action="store_true", help="Live-Eingriff ausdrücklich freigeben")
    p.add_argument("--conversation")
    p.add_argument("--cwd")
    p.add_argument("--model")
    p.add_argument("--force-pane", action="store_true")
    p.add_argument("--no-resume-prompt", action="store_true", help="Weckruf nach dem Wechsel auslassen")
    p.add_argument("--reason", choices=BOUNCE_REASONS, default="switch_epoch",
                   help="Grund des Eingriffs; auth_401/quota_reached erlauben Bounce auch auf Architekten-Tabs")
    p.add_argument("--quelle", help="Zielbindung: Nachrichten-ID oder Vertragsname (Pflicht bei auth_401/quota_reached)")
    p.add_argument("--allow-focused", action="store_true", help="nur ausdrücklich benannte fokussierte Pane")
    p.add_argument("--allow-default-model", action="store_true", help="Restart ohne --model erlauben, wenn im Prozess keins gesetzt war")
    p.add_argument("--allow-large-db", action="store_true", help="Große Konversations-DB über 150 MiB (bis 1 GiB) mit Warnung bouncen")
    p.add_argument("--allow-daemon-bounce", action="store_true", help="Erlaubt Bounce bei reinen idle_listener_daemon-Nachfahren (auch bei switch_epoch)")
    p.add_argument("--replay-msg-id", action="append", default=[], dest="replay_msg_ids",
                   help="abgebrochene Briefkasten-Nachricht im Weckruf nennen (wiederholbar)")
    return parser


def run(args: argparse.Namespace) -> str:
    adapter = get_adapter(args.provider)
    validate_agy_binary_override()  # vor jedem Vorgang, der agy startet
    if args.verb == "save":
        return cmd_save(adapter, args.slot, args.label)
    if args.verb == "login":
        return cmd_login(adapter, args.slot, args.label)
    if args.verb == "use":
        return cmd_use(adapter, args.slot)
    if args.verb == "prefer":
        return cmd_prefer(adapter, args.slot)
    if args.verb == "retire":
        return cmd_retire(adapter, args.slot, args.force)
    if args.verb == "heal":
        return cmd_heal(adapter)
    if args.verb == "status":
        return cmd_status(adapter, args.json, args.write_quotas)
    if args.verb == "stale-panes":
        return cmd_stale_panes(adapter, args.json)
    if args.verb == "install-watcher":
        return cmd_install_watcher(adapter, args.dry_run, args.unit_dir)
    if args.verb == "install-heal-timer":
        return cmd_install_heal_timer(
            adapter, args.interval, args.systemd_dir,
            activate=not args.no_systemctl, as_json=args.json,
        )
    if args.verb == "auto-switch":
        return cmd_auto_switch(
            adapter,
            as_json=args.json,
            dry_run=args.dry_run,
            max_quota_age=args.max_quota_age,
            cooldown=args.cooldown,
            force_probe=args.force_probe,
            reactive_exhausted=args.reactive_exhausted,
            no_bounce=args.no_bounce,
            max_bounces=args.max_bounces,
            quiet_recheck=args.quiet_recheck,
        )
    if args.verb == "install-autoswitch-timer":
        return cmd_install_autoswitch_timer(
            adapter,
            interval=args.interval,
            max_quota_age=args.max_quota_age,
            cooldown=args.cooldown,
            max_bounces=args.max_bounces,
            unit_dir=args.systemd_dir,
            activate=not args.no_systemctl,
            as_json=args.json,
        )
    if args.verb == "bounce-stale":
        return cmd_bounce_stale(adapter, args)
    raise CliError(f"Unbekanntes Verb {args.verb!r}.", 2)


def cmd_bounce_stale(adapter: AgyAdapter, args: argparse.Namespace, herdr: Any = None) -> str:
    herdr = herdr or HerdrCli()
    # getattr mit Standardwerten: ältere Aufrufer mit schmalem Namespace bleiben gültig.
    plan = plan_bounce(
        adapter, args.pane_id, herdr,
        conversation=args.conversation, cwd=args.cwd, model=args.model, force_pane=args.force_pane,
        reason=getattr(args, "reason", "switch_epoch"),
        allow_focused=getattr(args, "allow_focused", False),
        source=getattr(args, "quelle", None),
        replay_msg_ids=getattr(args, "replay_msg_ids", None),
        allow_default_model=getattr(args, "allow_default_model", False),
        allow_large_db=getattr(args, "allow_large_db", False),
        allow_daemon_bounce=getattr(args, "allow_daemon_bounce", False),
    )
    if args.dry_run:
        plan["dry_run"] = True
        return json.dumps(plan, indent=2, ensure_ascii=False)
    if not args.yes:
        raise CliError("Live-Eingriff nur mit --yes; zur Prüfung zuerst --dry-run verwenden.", 2)
    return json.dumps(
        execute_bounce(adapter, plan, herdr, resume_prompt=not args.no_resume_prompt, quiet_recheck_s=QUIET_RECHECK_S),
        indent=2, ensure_ascii=False,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        output = run(args)
    except CliError as exc:
        print(f"llm-account: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
