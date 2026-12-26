"""OS-gestützte Daemon-Klassifikation und Option-2-Auto-Switch-Policy für llm_account.

Alle Prüfungen arbeiten strikt fail-closed: unlesbare `/proc`-Pfade, fehlende
`LISTEN`-Sockets, geschützte Prozesse, gemischte Nachfahrengruppen, fehlende
oder veraltete `quotas.json`-Daten und nicht-gesunde Zielkonten führen stets
zur Blockierung.
"""

from __future__ import annotations

import math
import os
import re
import stat
import time
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

DAEMON_CLASS_IDLE_LISTENER = "idle_listener_daemon"
DAEMON_CLASS_ACTIVE_WORK = "active_work"
DAEMON_AGG_NONE = "none"
DAEMON_AGG_PURE_IDLE_LISTENER = "pure_idle_listener_daemon"
DAEMON_AGG_ACTIVE_WORK = "active_work"

DAEMON_MIN_AGE_S = 120.0
DAEMON_MAX_CPU_RATIO = 0.01
DAEMON_MAX_CPU_DELTA_S = 0.05
AUTONOMOUS_DEAD_ACCOUNT_REASONS = frozenset({"quota_reached", "auth_401"})

DEFAULT_PROTECTED_PROCESS_NAMES = frozenset({
    "agy",
    "claude",
    "codex",
    "subagent-dispatch",
    "git",
    "dpkg",
    "apt",
    "apt-get",
})

_SOCKET_FD_RE = re.compile(r"socket:\[(\d+)\]")
_TCP_LISTEN_STATE = "0A"


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _default_is_protected(rec: dict[str, Any]) -> bool:
    """Fallback-Prüfung für geschützte Prozesse anhand von name, argv[:3] und cmd."""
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
    return any(tok in DEFAULT_PROTECTED_PROCESS_NAMES or tok.startswith("apt-") for tok in tokens)


def read_pid_socket_inodes(proc_root: Path, pid: int) -> set[str] | None:
    """Liest alle Socket-Inodes aus `/proc/<pid>/fd`; gibt bei Fehlern fail-closed `None` zurück."""
    fd_dir = proc_root / str(pid) / "fd"
    try:
        entries = list(fd_dir.iterdir())
    except OSError:
        return None
    inodes: set[str] = set()
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            return None
        match = _SOCKET_FD_RE.fullmatch(target)
        if match:
            inodes.add(match.group(1))
    return inodes


def read_listening_tcp_inodes(proc_root: Path, pid: int | None = None) -> set[str] | None:
    """Liest TCP/TCP6-LISTEN-Inodes (`0A`) aus `/proc/<pid>/net` oder `/proc/net`; `None` bei Fehler."""
    net_dir = proc_root / "net"
    if pid is not None:
        pid_net = proc_root / str(pid) / "net"
        try:
            st = os.lstat(pid_net)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            if stat.S_ISDIR(st.st_mode):
                net_dir = pid_net

    listening: set[str] = set()
    read_any = False
    for filename in ("tcp", "tcp6"):
        path = net_dir / filename
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except OSError:
            return None
        read_any = True
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 10:
                continue
            if parts[3].upper() != _TCP_LISTEN_STATE:
                continue
            inode = parts[9]
            if inode.isdigit() and inode != "0":
                listening.add(inode)
    if not read_any:
        return None
    return listening


def has_listen_socket(proc_root: Path, pid: int) -> tuple[bool, list[str], str]:
    """Prüft, ob `pid` mindestens einen offenen Socket-FD im Zustand TCP-LISTEN (`0A`) hält."""
    sock_inodes = read_pid_socket_inodes(proc_root, pid)
    if sock_inodes is None:
        return False, [], "proc_fd_unreadable"
    if not sock_inodes:
        return False, [], "no_socket_fds"
    listen_inodes = read_listening_tcp_inodes(proc_root, pid=pid)
    if listen_inodes is None:
        return False, [], "proc_net_tcp_unreadable"
    matched = sorted(sock_inodes & listen_inodes)
    if not matched:
        return False, [], "no_listen_socket"
    return True, matched, "listen_socket_present"


def _classification_entry(
    rec: dict[str, Any],
    classification: str,
    reason: str,
    listen_inodes: list[str] | None = None,
) -> dict[str, Any]:
    raw_pid = rec.get("pid")
    pid_val = int(raw_pid) if _is_valid_int(raw_pid) else None
    return {
        "pid": pid_val,
        "name": rec.get("name"),
        "cmd": rec.get("cmd"),
        "classification": classification,
        "is_idle_listener_daemon": classification == DAEMON_CLASS_IDLE_LISTENER,
        "reason": reason,
        "listen_inodes": list(listen_inodes or []),
    }


def classify_descendant(
    proc_root: Path,
    rec: dict[str, Any],
    *,
    prev: dict[str, Any] | None = None,
    min_age_s: float = DAEMON_MIN_AGE_S,
    max_cpu_ratio: float = DAEMON_MAX_CPU_RATIO,
    max_cpu_delta_s: float = DAEMON_MAX_CPU_DELTA_S,
    is_protected_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Klassifiziert einen einzelnen Nachfahrenprozess als `idle_listener_daemon` oder `active_work`."""
    protected_fn = is_protected_fn or _default_is_protected
    if protected_fn(rec):
        label = str(rec.get("name") or rec.get("cmd") or "")[:40]
        return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, f"protected_process:{label}")

    raw_pid = rec.get("pid")
    start_ticks = rec.get("start_ticks")
    age_s = rec.get("age_s")
    cpu_s = rec.get("cpu_s")
    if (
        not _is_valid_int(raw_pid)
        or raw_pid <= 0
        or not _is_valid_int(start_ticks)
        or start_ticks < 0
        or not _is_finite_number(age_s)
        or float(age_s) < 0.0
        or not _is_finite_number(cpu_s)
        or float(cpu_s) < 0.0
    ):
        return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "invalid_proc_identity")

    if float(age_s) < float(min_age_s):
        return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "too_young")

    cpu_ratio = float(cpu_s) / max(float(age_s), 1.0)
    if cpu_ratio > float(max_cpu_ratio):
        return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "cpu_ratio_too_high")

    if prev is not None:
        prev_pid = prev.get("pid")
        prev_ticks = prev.get("start_ticks")
        prev_cpu = prev.get("cpu_s")
        if (
            prev_pid != raw_pid
            or not _is_valid_int(prev_ticks)
            or prev_ticks != start_ticks
            or not _is_finite_number(prev_cpu)
        ):
            return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "identity_changed")
        cpu_delta = max(0.0, float(cpu_s) - float(prev_cpu))
        if cpu_delta >= float(max_cpu_delta_s):
            return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "cpu_delta_active")
        prev_io = prev.get("io_write_bytes")
        curr_io = rec.get("io_write_bytes")
        if (
            not _is_valid_int(prev_io)
            or prev_io < 0
            or not _is_valid_int(curr_io)
            or curr_io < 0
        ):
            return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "io_write_unreadable")
        if curr_io > prev_io:
            return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "io_write_active")

    listen_ok, listen_inodes, listen_reason = has_listen_socket(proc_root, int(raw_pid))
    if not listen_ok:
        return _classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, listen_reason)

    return _classification_entry(rec, DAEMON_CLASS_IDLE_LISTENER, "idle_listener_daemon", listen_inodes)


def classify_descendants(
    proc_root: Path,
    descendants: list[dict[str, Any]],
    *,
    prev_by_key: dict[tuple[int, int | None], dict[str, Any]] | None = None,
    min_age_s: float = DAEMON_MIN_AGE_S,
    max_cpu_ratio: float = DAEMON_MAX_CPU_RATIO,
    max_cpu_delta_s: float = DAEMON_MAX_CPU_DELTA_S,
    is_protected_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Aggregiert alle Nachfahren zu `none`, `pure_idle_listener_daemon` oder `active_work`."""
    if not descendants:
        return {
            "classification": DAEMON_AGG_NONE,
            "is_pure_idle_listener_daemon": False,
            "total_count": 0,
            "idle_listener_count": 0,
            "active_work_count": 0,
            "items": [],
            "reasons": [],
        }

    items: list[dict[str, Any]] = []
    for rec in descendants:
        if prev_by_key is not None:
            raw_pid = rec.get("pid")
            key = (int(raw_pid), rec.get("start_ticks")) if _is_valid_int(raw_pid) else None
            if key is None or key not in prev_by_key:
                items.append(_classification_entry(rec, DAEMON_CLASS_ACTIVE_WORK, "new_descendant_spawned"))
                continue
            prev_rec = prev_by_key[key]
        else:
            prev_rec = None
        items.append(
            classify_descendant(
                proc_root,
                rec,
                prev=prev_rec,
                min_age_s=min_age_s,
                max_cpu_ratio=max_cpu_ratio,
                max_cpu_delta_s=max_cpu_delta_s,
                is_protected_fn=is_protected_fn,
            )
        )

    idle_count = sum(1 for item in items if item["is_idle_listener_daemon"])
    active_count = len(items) - idle_count
    is_pure = bool(items) and active_count == 0
    return {
        "classification": DAEMON_AGG_PURE_IDLE_LISTENER if is_pure else DAEMON_AGG_ACTIVE_WORK,
        "is_pure_idle_listener_daemon": is_pure,
        "total_count": len(items),
        "idle_listener_count": idle_count,
        "active_work_count": active_count,
        "items": items,
        "reasons": [item["reason"] for item in items if not item["is_idle_listener_daemon"]],
    }


def _extract_effective_lane_pcts(lane_data: dict[str, Any]) -> tuple[float | None, float | None]:
    raw_weekly = lane_data.get("weekly_pct")
    weekly_pct = float(raw_weekly) if _is_finite_number(raw_weekly) else None
    raw_five = lane_data.get("five_hour_pct")
    if _is_finite_number(raw_five):
        five_hour_pct: float | None = float(raw_five)
    elif weekly_pct is not None and weekly_pct >= 100.0:
        five_hour_pct = 100.0
    else:
        five_hour_pct = None
    return weekly_pct, five_hour_pct


def has_healthy_target_account(
    reg_block: dict[str, Any],
    quotas_snap: dict[str, Any] | None,
    *,
    provider_name: str,
    primary_lane: str,
    primary_switch_threshold: float,
    quarantined_slots: set[str] | None = None,
    quota_max_age_s: float = 300.0,
    now: float | None = None,
    disk_token_healthy: bool = True,
) -> tuple[bool, str]:
    """Prüft fail-closed, ob das aktuelle Zielkonto laut Registry, Token und Quotas gesund ist."""
    if not disk_token_healthy:
        return False, "disk_token_unhealthy"
    if not isinstance(reg_block, dict):
        return False, "registry_invalid"
    active_slot = reg_block.get("active_account")
    if not isinstance(active_slot, str) or not active_slot:
        return False, "no_active_account"
    if quarantined_slots and active_slot in quarantined_slots:
        return False, "target_slot_quarantined"

    slots = reg_block.get("slots")
    if not isinstance(slots, list):
        return False, "registry_slots_missing"
    reg_slot = next((s for s in slots if isinstance(s, dict) and s.get("id") == active_slot), None)
    if reg_slot is None or reg_slot.get("state") != "active":
        return False, "target_slot_not_active_in_registry"

    if not isinstance(quotas_snap, dict):
        return False, "quotas_missing"
    updated = quotas_snap.get("updated_epoch")
    if not _is_finite_number(updated):
        return False, "quotas_timestamp_invalid"
    current = time.time() if now is None else float(now)
    if (current - float(updated)) > float(quota_max_age_s):
        return False, "quotas_stale"

    providers = quotas_snap.get("providers")
    prov = providers.get(provider_name) if isinstance(providers, dict) else None
    if not isinstance(prov, dict):
        return False, "quotas_provider_missing"
    if prov.get("active_account") != active_slot or prov.get("switch_epoch") != reg_block.get("switch_epoch"):
        return False, "quotas_mismatch"

    accounts = prov.get("accounts")
    if not isinstance(accounts, list):
        return False, "quotas_accounts_missing"
    acc = next((a for a in accounts if isinstance(a, dict) and a.get("id") == active_slot), None)
    if acc is None:
        return False, "target_slot_missing_in_quotas"
    if acc.get("state") != "active":
        return False, "target_slot_not_active"
    if acc.get("auth_state") != "ok":
        return False, "target_auth_not_ok"

    lanes = acc.get("lanes")
    lane_data = lanes.get(primary_lane) if isinstance(lanes, dict) else None
    if not isinstance(lane_data, dict):
        return False, "target_lane_missing"

    weekly_pct, five_hour_pct = _extract_effective_lane_pcts(lane_data)
    if weekly_pct is None or five_hour_pct is None:
        return False, "target_quota_missing"
    threshold = float(primary_switch_threshold)
    if weekly_pct <= threshold or five_hour_pct <= threshold:
        return False, "target_quota_at_or_below_threshold"
    return True, "healthy"


def evaluate_daemon_bounce_eligibility(
    *,
    reason: str,
    pane_status: str | None,
    ready_statuses: AbstractSet[str],
    composer_draft_state: bool | None,
    statusline_active_turn_flag: bool,
    descendants_classification: dict[str, Any],
    healthy_target_available: bool,
    allow_daemon_bounce: bool = False,
    other_blockers: Sequence[str] = (),
) -> dict[str, Any]:
    """Entscheidet fail-closed über Option-2-Auto-Bounce oder `--allow-daemon-bounce`-Freigabe."""
    blocking_reasons: list[str] = []
    if not allow_daemon_bounce and reason not in AUTONOMOUS_DEAD_ACCOUNT_REASONS:
        blocking_reasons.append("reason_not_autonomous_dead_account")
    if pane_status not in ready_statuses:
        blocking_reasons.append("pane_not_ready")
    if composer_draft_state is not False:
        blocking_reasons.append("composer_draft_or_unknown")
    if statusline_active_turn_flag:
        blocking_reasons.append("active_turn")
    if not isinstance(descendants_classification, dict) or not descendants_classification.get(
        "is_pure_idle_listener_daemon"
    ):
        blocking_reasons.append("not_pure_idle_listener_daemon")
    if not healthy_target_available:
        blocking_reasons.append("no_healthy_target_account")
    for blocker in other_blockers:
        if blocker and blocker not in blocking_reasons:
            blocking_reasons.append(str(blocker))

    return {
        "allowed": not blocking_reasons,
        "mode": "explicit_flag" if allow_daemon_bounce else "autonomous_dead_account",
        "reason": reason,
        "blocking_reasons": blocking_reasons,
        "descendant_classification": (
            descendants_classification.get("classification")
            if isinstance(descendants_classification, dict)
            else None
        ),
    }
