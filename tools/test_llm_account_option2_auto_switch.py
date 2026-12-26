"""Tests für Option 2: OS-basierte Daemon-Klassifikation und autonomen Auto-Bounce bei totem Konto."""

# ruff: noqa: F811  (pytest-Fixtures werden aus test_bounce_stale/test_llm_account importiert)

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS = os.path.dirname(os.path.abspath(__file__))
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

import llm_account as la  # noqa: E402
import llm_account_daemon_policy as dp  # noqa: E402
from test_bounce_stale import BTIME, CONV_OLD, EMPTY_SCREEN, MODEL, SWITCH_EPOCH, TICKS, add_agy, chat_args, fake_chat, pane, world  # noqa: E402,F401
from test_llm_account import env, write_account  # noqa: E402,F401

AD = la.ADAPTERS["agy"]
QUOTA_SCREEN = (
    "─" * 40 + "\n>\n" + "─" * 40 + "\n"
    "Individual quota reached. Please upgrade.\n"
    "? for shortcuts\n"
)
AUTH_401_SCREEN = (
    "─" * 40 + "\n>\n" + "─" * 40 + "\n"
    "HTTP 401 Unauthorized: token expired\n"
    "? for shortcuts\n"
)
TASK_IDLE_QUOTA_SCREEN = (
    "─" * 40 + "\n>\n" + "─" * 40 + "\n"
    "Individual quota reached. Please upgrade.\n"
    "? for shortcuts · 1 task(s)\n"
)
TASK_IDLE_SWITCH_SCREEN = (
    "─" * 40 + "\n>\n" + "─" * 40 + "\n"
    "● [12:00:00] uvicorn running\n"
    "? for shortcuts · 1 task(s)\n"
)
ACTIVE_TURN_QUOTA_SCREEN = (
    "─" * 40 + "\n>\n" + "─" * 40 + "\n"
    "Individual quota reached. Please upgrade.\n"
    "esc to interrupt · 1 task(s)\n"
)
DRAFT_QUOTA_SCREEN = (
    "─" * 40 + "\n> bitte weiterarbeiten\n" + "─" * 40 + "\n"
    "Individual quota reached. Please upgrade.\n"
    "? for shortcuts\n"
)


@pytest.fixture(autouse=True)
def _isolate_option2_env(tmp_path, monkeypatch):
    rollen_path = tmp_path / "rollen.json"
    rollen_path.write_text(json.dumps({"rollen": {"nr1": {"pane_id": "w0:p0"}}}), encoding="utf-8")
    monkeypatch.setenv("HERDR_ROLLEN_PATH", str(rollen_path))
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(tmp_path / "no-catalog.json"))
    monkeypatch.setattr(la, "DRAIN_QUIESCENCE_SAMPLE_S", 0.0)
    monkeypatch.setattr(la, "QUIET_RECHECK_S", 0.0)
    monkeypatch.setattr(la, "_load_hugo_role_maps_checked", lambda: (({}, {}, ()), None))
    monkeypatch.setattr(la, "_focused_idle_settled", lambda *_a, **_kw: (False, 0.0))


class _Option2Herdr:
    """Fake-Herdr für End-to-End-Option-2-Tests inkl. Exit- und Neustart-Simulation."""

    def __init__(
        self,
        panes: list[dict],
        *,
        proc: Path,
        cwd: str,
        screens: dict[str, str] | None = None,
        tab_labels: dict[str, str] | None = None,
        agent_pids: dict[str, int] | None = None,
        conv_id: str = CONV_OLD,
    ) -> None:
        self.panes = panes
        self.proc = proc
        self.cwd = cwd
        self.screens = screens or {}
        self.tab_labels = tab_labels or {}
        self.agent_pids = agent_pids or {}
        self.conv_id = conv_id
        self.calls: list[tuple[str, str]] = []
        self.foreground = ["zsh"]
        self.marker = Path(os.environ["FAKE_CHAT_MARKER"]) if os.environ.get("FAKE_CHAT_MARKER") else None

    def pane_list(self) -> list[dict]:
        if self.marker is not None and self.marker.exists():
            return [{**p, "agent_status": "working"} for p in self.panes]
        return list(self.panes)

    def tab_label(self, tab_id: str) -> str:
        return self.tab_labels.get(tab_id, "bauer")

    def screen_text(self, pane_id: str) -> str:
        raw = self.screens.get(pane_id, EMPTY_SCREEN)
        pid = self.agent_pids.get(pane_id)
        if pid is not None and not la.find_active_descendants(self.proc, pid):
            lines = [ln for ln in raw.splitlines() if "1 task(s)" not in ln and "uvicorn running" not in ln]
            if len(lines) != len(raw.splitlines()):
                return "\n".join(lines) + "\n? for shortcuts\n"
        return raw

    def foreground_names(self, pane_id: str) -> list[str]:
        return list(self.foreground)

    def send_keys(self, pane_id: str, key: str) -> None:
        return None

    def run(self, pane_id: str, text: str) -> None:
        self.calls.append((pane_id, text))
        if text == "/exit":
            pid = self.agent_pids.get(pane_id)
            if pid is not None and (self.proc / str(pid)).exists():
                shutil.rmtree(self.proc / str(pid))
            self.screens[pane_id] = EMPTY_SCREEN
        elif "agy --conversation" in text:
            new_pid = 8800 + len(self.calls)
            add_agy(self.proc, new_pid, pane_id, conv=self.conv_id, start_epoch=int(time.time()), cwd=self.cwd)
            self.agent_pids[pane_id] = new_pid
            self.screens[pane_id] = EMPTY_SCREEN


def _write_proc_node(
    proc: Path,
    pid: int,
    *,
    ppid: int,
    name: str,
    argv: list[str],
    age_s: float = 300.0,
    cpu_s: float = 0.2,
    start_ticks: int | None = None,
    pgid: int | None = None,
    write_bytes: int = 512,
    socket_inode: str | None = None,
    listen_state: str = "0A",
    use_ipv6: bool = False,
    use_per_pid_net: bool = False,
    create_net_file: bool = True,
) -> dict:
    """Legt einen Fake-`/proc/<pid>`-Eintrag inkl. optionalem FD-Symlink und TCP/TCP6-LISTEN-Tabelle an."""
    now = time.time()
    btime = int(now - 10_000)
    stat_file = proc / "stat"
    if stat_file.exists():
        for line in stat_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
    else:
        stat_file.write_text(f"btime {btime}\n", encoding="utf-8")

    eff_ticks = start_ticks if start_ticks is not None else max(1, int((now - age_s - btime) * TICKS))
    cpu_ticks = max(0, int(round(cpu_s * TICKS)))
    eff_pgid = pgid if pgid is not None else pid

    pdir = proc / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "status").write_text(f"Name:\t{name}\nState:\tS (sleeping)\nPPid:\t{ppid}\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    fields = (
        ["S", str(ppid), str(eff_pgid)]
        + ["0"] * 8
        + [str(cpu_ticks), "0"]
        + ["0"] * 6
        + [str(eff_ticks), "0", "0"]
    )
    (pdir / "stat").write_text(f"{pid} ({name}) " + " ".join(fields) + "\n", encoding="utf-8")
    (pdir / "io").write_text(f"read_bytes: 0\nwrite_bytes: {write_bytes}\n", encoding="utf-8")

    fd_dir = pdir / "fd"
    fd_dir.mkdir(exist_ok=True)
    if socket_inode is not None:
        link = fd_dir / "3"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(f"socket:[{socket_inode}]", link)
        if create_net_file:
            net_dir = (pdir / "net") if use_per_pid_net else (proc / "net")
            net_dir.mkdir(parents=True, exist_ok=True)
            net_name = "tcp6" if use_ipv6 else "tcp"
            header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            row = (
                f"   0: 0100007F:1F40 00000000:0000 {listen_state} "
                f"00000000:00000000 00:00000000 00000000  1000        0 {socket_inode} 1 0 0 0 0 0\n"
            )
            net_path = net_dir / net_name
            if net_path.exists():
                existing = net_path.read_text(encoding="utf-8")
                if row.strip() not in existing:
                    net_path.write_text(existing + row, encoding="utf-8")
            else:
                net_path.write_text(header + row, encoding="utf-8")

    return {
        "pid": pid,
        "name": name,
        "cmd": " ".join(argv),
        "argv": argv[:4],
        "age_s": age_s,
        "cpu_s": cpu_s,
        "pgid": eff_pgid,
        "start_ticks": eff_ticks,
        "io_write_bytes": write_bytes,
    }


def _setup_healthy_target(world, *, slot_id: str = "acc2", weekly_pct: int = 80, five_hour_pct: int = 90) -> None:
    email = f"{slot_id}@example.com"
    write_account(world.env.live, email)
    (world.env.state / "accounts.json").write_text(
        json.dumps({
            "version": 1,
            "providers": {
                "agy": {
                    "active_account": slot_id,
                    "switch_epoch": SWITCH_EPOCH,
                    "slots": [
                        {"id": "acc1", "label": "acc1", "email": "acc1@example.com", "state": "active"},
                        {"id": slot_id, "label": slot_id, "email": email, "state": "active"},
                    ],
                }
            },
        }),
        encoding="utf-8",
    )
    (world.env.state / "quotas.json").write_text(
        json.dumps({
            "updated_epoch": time.time(),
            "providers": {
                "agy": {
                    "active_account": slot_id,
                    "switch_epoch": SWITCH_EPOCH,
                    "accounts": [
                        {
                            "id": "acc1",
                            "state": "active",
                            "auth_state": "ok",
                            "lanes": {"gemini": {"weekly_pct": 0, "five_hour_pct": 0}},
                        },
                        {
                            "id": slot_id,
                            "state": "active",
                            "auth_state": "ok",
                            "lanes": {"gemini": {"weekly_pct": weekly_pct, "five_hour_pct": five_hour_pct}},
                        },
                    ],
                }
            },
        }),
        encoding="utf-8",
    )


def _auto_kill_sigterm(proc: Path):
    """Simuliert sauberes Prozessende bei SIGTERM für Tests von execute_bounce/_attempt_drain_bounce."""
    sent: list[tuple[int, int]] = []

    def _fake_signal(target: int, sig: int) -> bool:
        sent.append((target, sig))
        if target > 0 and sig in {signal.SIGTERM, signal.SIGKILL}:
            status_file = proc / str(target) / "status"
            if status_file.exists():
                status_file.write_text("Name:\tx\nState:\tZ (zombie)\nPPid:\t1\n", encoding="utf-8")
        return True

    return sent, _fake_signal


def test_os_daemon_classification_fail_closed(tmp_path):
    """B-02 (REQ-02): OS-Klassifikation trennt idle_listener_daemon sauber von active_work (fail-closed)."""
    proc = tmp_path / "proc"
    proc.mkdir()

    # 1. Reiner TCPv4-LISTEN-Daemon (>= 120s, ~0% CPU, Socket im Zustand 0A)
    d1 = _write_proc_node(
        proc, 2001, ppid=1000, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=300.0, cpu_s=0.3, socket_inode="10001", listen_state="0A",
    )
    # 2. Reiner TCPv6-LISTEN-Daemon über per-PID net/tcp6
    d2 = _write_proc_node(
        proc, 2002, ppid=1000, name="node", argv=["node", "server.js"],
        age_s=400.0, cpu_s=0.4, socket_inode="10002", listen_state="0A", use_ipv6=True, use_per_pid_net=True,
    )
    cls_pure = dp.classify_descendants(proc, [d1, d2])
    assert cls_pure["classification"] == "pure_idle_listener_daemon"
    assert cls_pure["is_pure_idle_listener_daemon"] is True
    assert cls_pure["idle_listener_count"] == 2
    assert cls_pure["active_work_count"] == 0
    assert dp.has_listen_socket(proc, 2001) == (True, ["10001"], "listen_socket_present")
    assert all(
        item["classification"] == "idle_listener_daemon" and item["reason"] == "idle_listener_daemon"
        for item in cls_pure["items"]
    )

    # 3. Fehlender LISTEN-Socket (ESTABLISHED 01 statt 0A oder gar kein Socket-FD) -> active_work
    no_listen = _write_proc_node(
        proc, 2003, ppid=1000, name="python3", argv=["python3", "worker.py"],
        age_s=300.0, cpu_s=0.1, socket_inode="10003", listen_state="01",
    )
    cls_no_listen = dp.classify_descendants(proc, [no_listen])
    assert cls_no_listen["classification"] == "active_work"
    assert cls_no_listen["is_pure_idle_listener_daemon"] is False
    assert cls_no_listen["reasons"] == ["no_listen_socket"]

    missing_listen_socket = _write_proc_node(
        proc, 2008, ppid=1000, name="python3", argv=["python3", "batch.py"],
        age_s=300.0, cpu_s=0.1, socket_inode=None,
    )
    cls_missing_sock = dp.classify_descendants(proc, [missing_listen_socket])
    assert cls_missing_sock["classification"] == "active_work"
    assert cls_missing_sock["is_pure_idle_listener_daemon"] is False
    assert cls_missing_sock["reasons"] == ["no_socket_fds"]

    # 4. Unlesbares /proc/<pid>/fd -> fail-closed active_work
    unreadable_fd = _write_proc_node(
        proc, 2004, ppid=1000, name="uvicorn", argv=["uvicorn", "secret:app"],
        age_s=300.0, cpu_s=0.1, socket_inode="10004", listen_state="0A",
    )
    os.chmod(proc / "2004" / "fd", 0o000)
    try:
        if os.geteuid() != 0:
            cls_unreadable = dp.classify_descendants(proc, [unreadable_fd])
            assert cls_unreadable["classification"] == "active_work"
            assert cls_unreadable["reasons"] == ["proc_fd_unreadable"]
    finally:
        os.chmod(proc / "2004" / "fd", 0o755)

    # 5. Fehlendes /proc/net/tcp|tcp6 -> fail-closed active_work
    proc_no_net = tmp_path / "proc_no_net"
    proc_no_net.mkdir()
    no_net_rec = _write_proc_node(
        proc_no_net, 2005, ppid=1000, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=300.0, cpu_s=0.1, socket_inode="10005", create_net_file=False,
    )
    cls_no_net = dp.classify_descendants(proc_no_net, [no_net_rec])
    assert cls_no_net["classification"] == "active_work"
    assert cls_no_net["reasons"] == ["proc_net_tcp_unreadable"]

    # 6. Zu jung, zu hohe CPU, CPU-Delta oder IO-Wachstum -> active_work
    young = _write_proc_node(
        proc, 2006, ppid=1000, name="uvicorn", argv=["uvicorn", "y:app"],
        age_s=30.0, cpu_s=0.0, socket_inode="10006", listen_state="0A",
    )
    cls_too_young = dp.classify_descendants(proc, [young])
    assert cls_too_young["classification"] == "active_work"
    assert cls_too_young["is_pure_idle_listener_daemon"] is False
    assert cls_too_young["reasons"] == ["too_young"]

    high_cpu = _write_proc_node(
        proc, 2007, ppid=1000, name="uvicorn", argv=["uvicorn", "c:app"],
        age_s=200.0, cpu_s=5.0, socket_inode="10007", listen_state="0A",
    )
    cls_cpu_ratio = dp.classify_descendants(proc, [high_cpu])
    assert cls_cpu_ratio["classification"] == "active_work"
    assert cls_cpu_ratio["is_pure_idle_listener_daemon"] is False
    assert cls_cpu_ratio["reasons"] == ["cpu_ratio_too_high"]

    d1_cpu_busy = {**d1, "cpu_s": d1["cpu_s"] + 0.1}
    cls_cpu_delta = dp.classify_descendants(
        proc, [d1_cpu_busy], prev_by_key={(d1["pid"], d1["start_ticks"]): d1}
    )
    assert cls_cpu_delta["classification"] == "active_work"
    assert cls_cpu_delta["is_pure_idle_listener_daemon"] is False
    assert cls_cpu_delta["reasons"] == ["cpu_delta_active"]
    cpu_active = (cls_cpu_ratio, cls_cpu_delta)
    assert all(res["classification"] == "active_work" and not res["is_pure_idle_listener_daemon"] for res in cpu_active)

    d1_io_busy = {**d1, "io_write_bytes": d1["io_write_bytes"] + 128}
    cls_io_busy = dp.classify_descendants(
        proc, [d1_io_busy], prev_by_key={(d1["pid"], d1["start_ticks"]): d1}
    )
    assert cls_io_busy["classification"] == "active_work"
    assert cls_io_busy["is_pure_idle_listener_daemon"] is False
    assert cls_io_busy["reasons"] == ["io_write_active"]

    # 6b. F7: Unlesbares /proc/<pid>/io (io_write_bytes is None) im 2-Messungen-Vergleich -> fail-closed active_work
    d1_io_none_curr = {**d1, "io_write_bytes": None}
    cls_io_none_curr = dp.classify_descendants(
        proc, [d1_io_none_curr], prev_by_key={(d1["pid"], d1["start_ticks"]): d1}
    )
    assert cls_io_none_curr["classification"] == "active_work"
    assert cls_io_none_curr["is_pure_idle_listener_daemon"] is False
    assert cls_io_none_curr["reasons"] == ["io_write_unreadable"]

    d1_io_none_prev = {**d1, "io_write_bytes": None}
    cls_io_none_prev = dp.classify_descendants(
        proc, [d1], prev_by_key={(d1["pid"], d1["start_ticks"]): d1_io_none_prev}
    )
    assert cls_io_none_prev["classification"] == "active_work"
    assert cls_io_none_prev["reasons"] == ["io_write_unreadable"]

    # 7. Gemischte Nachfahren (1 idle_listener_daemon + 1 active_work) -> active_work!
    mixed_descendants = dp.classify_descendants(proc, [d1, no_listen])
    assert mixed_descendants["classification"] == "active_work"
    assert mixed_descendants["is_pure_idle_listener_daemon"] is False
    assert mixed_descendants["idle_listener_count"] == 1
    assert mixed_descendants["active_work_count"] == 1

    # 8. F7: Geschützte Prozesse gelten auch ohne explizite is_protected_fn (is_protected_fn=None) immer als active_work
    for idx, pname in enumerate(
        ["git", "subagent-dispatch", "agy", "claude", "codex", "dpkg", "apt", "apt-get", "apt-cache"],
        start=2100,
    ):
        prot = _write_proc_node(
            proc, idx, ppid=1000, name=pname, argv=[pname, "--serve"],
            age_s=500.0, cpu_s=0.1, socket_inode=str(11000 + idx), listen_state="0A",
        )
        is_protected_fn_none = dp.classify_descendants(proc, [prot], is_protected_fn=None)
        assert is_protected_fn_none["classification"] == "active_work"
        assert is_protected_fn_none["is_pure_idle_listener_daemon"] is False
        assert is_protected_fn_none["reasons"][0].split(":")[0] == "protected_process"
        res_prot = dp.classify_descendants(proc, [prot], is_protected_fn=la._is_protected_descendant)
        assert res_prot["classification"] == "active_work"
        assert res_prot["is_pure_idle_listener_daemon"] is False
        assert res_prot["reasons"][0].split(":")[0] == "protected_process"


def test_has_healthy_target_account_fail_closed():
    """B-05 (REQ-05): Zielkonto-Prüfung akzeptiert nur frische, aktive, gesunde Ziel-Slots."""
    now = 1_800_000_000.0
    reg_ok = {
        "active_account": "acc2",
        "switch_epoch": 1234.0,
        "slots": [{"id": "acc2", "state": "active"}],
    }
    snap_ok = {
        "updated_epoch": now - 10.0,
        "providers": {
            "agy": {
                "active_account": "acc2",
                "switch_epoch": 1234.0,
                "accounts": [
                    {
                        "id": "acc2",
                        "state": "active",
                        "auth_state": "ok",
                        "lanes": {"gemini": {"weekly_pct": 40, "five_hour_pct": 50}},
                    }
                ],
            }
        },
    }
    healthy_target_account, reason = dp.has_healthy_target_account(
        reg_ok, snap_ok, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    )
    assert healthy_target_account is True and reason == "healthy"

    # Untouched slot (weekly=100, five_hour_pct=None) -> healthy
    snap_untouched = json.loads(json.dumps(snap_ok))
    snap_untouched["providers"]["agy"]["accounts"][0]["lanes"]["gemini"] = {"weekly_pct": 100, "five_hour_pct": None}
    ok_u, _ = dp.has_healthy_target_account(
        reg_ok, snap_untouched, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    )
    assert ok_u is True

    # Negativfälle: fehlend, veraltet, retired, auth!=ok, Quarantäne, unter Schwelle, Disk-Token defekt
    assert dp.has_healthy_target_account(
        reg_ok, None, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    ) == (False, "quotas_missing")
    assert dp.has_healthy_target_account(
        reg_ok, {**snap_ok, "updated_epoch": now - 600.0},
        provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now,
    ) == (False, "quotas_stale")
    assert dp.has_healthy_target_account(
        reg_ok, snap_ok, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0,
        quarantined_slots={"acc2"}, now=now,
    ) == (False, "target_slot_quarantined")
    assert dp.has_healthy_target_account(
        reg_ok, snap_ok, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0,
        now=now, disk_token_healthy=False,
    ) == (False, "disk_token_unhealthy")

    snap_retired = json.loads(json.dumps(snap_ok))
    snap_retired["providers"]["agy"]["accounts"][0]["state"] = "retired"
    assert dp.has_healthy_target_account(
        reg_ok, snap_retired, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    ) == (False, "target_slot_not_active")

    snap_bad_auth = json.loads(json.dumps(snap_ok))
    snap_bad_auth["providers"]["agy"]["accounts"][0]["auth_state"] = "relogin_required"
    assert dp.has_healthy_target_account(
        reg_ok, snap_bad_auth, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    ) == (False, "target_auth_not_ok")

    snap_low = json.loads(json.dumps(snap_ok))
    snap_low["providers"]["agy"]["accounts"][0]["lanes"]["gemini"]["five_hour_pct"] = 2
    low_ok, low_reason = dp.has_healthy_target_account(
        reg_ok, snap_low, provider_name="agy", primary_lane="gemini", primary_switch_threshold=2.0, now=now
    )
    assert (low_ok, low_reason) == (False, "target_quota_at_or_below_threshold")

    elig_no_healthy = dp.evaluate_daemon_bounce_eligibility(
        reason="quota_reached",
        pane_status="idle",
        ready_statuses=la.READY_PANE_STATUSES,
        composer_draft_state=False,
        statusline_active_turn_flag=False,
        descendants_classification={"classification": "pure_idle_listener_daemon", "is_pure_idle_listener_daemon": True},
        healthy_target_available=low_ok,
    )
    assert elig_no_healthy["allowed"] is False
    assert "no_healthy_target_account" in elig_no_healthy["blocking_reasons"]


@pytest.mark.parametrize("reason_screen,expected_reason,pane_status", [
    (TASK_IDLE_QUOTA_SCREEN, "quota_reached", "idle"),
    (AUTH_401_SCREEN, "auth_401", "done"),
])
def test_autonomous_dead_account_bounces_pure_idle_listener_daemon(
    world, fake_chat, monkeypatch, reason_screen, expected_reason, pane_status
):
    """B-01 (REQ-01): Autonomer Bounce bei totem Konto + idle/done + reinem idle_listener_daemon + gesundem Ziel."""
    _setup_healthy_target(world)
    add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app.main:app", "--port", "8000"],
        age_s=360.0, cpu_s=0.2, socket_inode="20001", listen_state="0A",
    )
    desc_cls = dp.classify_descendants(world.proc, la.find_active_descendants(world.proc, 4242))
    assert desc_cls["classification"] == "pure_idle_listener_daemon"
    detected_reason = "quota_reached" if la.quota_reached_evidence(reason_screen) else "auth_401"
    assert detected_reason == expected_reason

    herdr = _Option2Herdr(
        [pane(status=pane_status, pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": reason_screen},
        tab_labels={"w1:t1": "#42 Server"},
        agent_pids={"w1:p1": 4242},
    )
    sent_signals, fake_signal = _auto_kill_sigterm(world.proc)
    monkeypatch.setattr(la, "_send_process_signal", fake_signal)

    bounces, summary = la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )

    assert summary["executed"] == 1, f"bounces={bounces} summary={summary}"
    assert len(bounces) == 1
    assert bounces[0]["status"] == "ok"
    assert bounces[0]["drained_processes"] == 1
    assert (5201, signal.SIGTERM) in sent_signals
    assert any(cmd == "/exit" for _, cmd in herdr.calls)
    assert any("agy --conversation" in cmd for _, cmd in herdr.calls)
    wakeup_args = chat_args(fake_chat)
    assert "w1:p1" in wakeup_args
    assert any("uvicorn app.main:app" in arg for arg in wakeup_args)

    if expected_reason == "quota_reached":
        for neg_idx, (neg_status, listen_state, expected_cls) in enumerate(
            [
                ("working", "0A", "pure_idle_listener_daemon"),
                ("unknown", "0A", "pure_idle_listener_daemon"),
                ("idle", "01", "active_work"),
            ],
            start=1,
        ):
            sub_proc = world.proc.parent / f"proc_b01_neg_{neg_idx}"
            sub_proc.mkdir(exist_ok=True)
            (sub_proc / "stat").write_text(f"btime {BTIME}\n", encoding="utf-8")
            monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(sub_proc))
            neg_state = world.env.state / "blocked-stale.json"
            if neg_state.exists():
                neg_state.unlink()
            add_agy(sub_proc, 4400 + neg_idx, "w1:p9", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
            _write_proc_node(
                sub_proc, 5400 + neg_idx, ppid=4400 + neg_idx, name="uvicorn", argv=["uvicorn", "app:app"],
                age_s=360.0, cpu_s=0.1, socket_inode=str(29000 + neg_idx), listen_state=listen_state,
            )
            assert dp.classify_descendants(
                sub_proc, la.find_active_descendants(sub_proc, 4400 + neg_idx)
            )["classification"] == expected_cls
            neg_herdr = _Option2Herdr(
                [pane(status=neg_status, pane_id="w1:p9")],
                proc=sub_proc,
                cwd=world.cwd,
                screens={"w1:p9": TASK_IDLE_QUOTA_SCREEN},
                tab_labels={"w1:t1": "#42 Server"},
                agent_pids={"w1:p9": 4400 + neg_idx},
            )
            if neg_herdr.marker is not None and neg_herdr.marker.exists():
                neg_herdr.marker.unlink()
            monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
            monkeypatch.setattr(
                la,
                "_send_process_signal",
                lambda *_a, **_kw: pytest.fail(f"Negativfall {neg_status}/{expected_cls} darf nicht killen"),
            )
            neg_bounces, neg_summary = la._run_autoswitch_phase3_bounces(
                AD,
                current_switch_epoch=SWITCH_EPOCH,
                dry_run=False,
                no_bounce=False,
                max_bounces=2,
                quiet_recheck=0.0,
                herdr=neg_herdr,
            )
            assert neg_summary["executed"] == 0
            assert all(b["status"] == "skipped" for b in neg_bounces)


def test_negative_guards_never_auto_bounce(world, monkeypatch):
    """B-04 (REQ-04): Strikte Negativtests — niemals Auto-Bounce bei verletzten Option-2-Grenzen."""
    # 1. Direkte Matrix auf evaluate_daemon_bounce_eligibility
    pure_cls = {"classification": "pure_idle_listener_daemon", "is_pure_idle_listener_daemon": True}
    active_cls = {"classification": "active_work", "is_pure_idle_listener_daemon": False}

    bad_cases = [
        dict(reason="quota_reached", pane_status="working", composer_draft_state=False,
             statusline_active_turn_flag=False, descendants_classification=pure_cls, healthy_target_available=True),
        dict(reason="quota_reached", pane_status="unknown", composer_draft_state=False,
             statusline_active_turn_flag=False, descendants_classification=pure_cls, healthy_target_available=True),
        dict(reason="quota_reached", pane_status="idle", composer_draft_state=False,
             statusline_active_turn_flag=False, descendants_classification=active_cls, healthy_target_available=True),
        dict(reason="quota_reached", pane_status="idle", composer_draft_state=False,
             statusline_active_turn_flag=False, descendants_classification=pure_cls, healthy_target_available=False),
        dict(reason="quota_reached", pane_status="idle", composer_draft_state=True,
             statusline_active_turn_flag=False, descendants_classification=pure_cls, healthy_target_available=True),
        dict(reason="quota_reached", pane_status="idle", composer_draft_state=False,
             statusline_active_turn_flag=True, descendants_classification=pure_cls, healthy_target_available=True),
        dict(reason="switch_epoch", pane_status="idle", composer_draft_state=False,
             statusline_active_turn_flag=False, descendants_classification=pure_cls, healthy_target_available=True),
    ]
    for case in bad_cases:
        res = dp.evaluate_daemon_bounce_eligibility(ready_statuses=la.READY_PANE_STATUSES, **case)
        assert res["allowed"] is False, f"Erwartete Sperre für {case}"
        if case["statusline_active_turn_flag"]:
            assert "active_turn" in res["blocking_reasons"]
        if not case["healthy_target_available"]:
            assert "no_healthy_target_account" in res["blocking_reasons"]

    protected_names = (
        "git",
        "subagent-dispatch",
        "agy",
        "claude",
        "codex",
        "dpkg",
        "apt",
        "apt-get",
    )
    assert set(protected_names) == set(la.DRAIN_PROTECTED_PROCESS_NAMES)
    assert la.statusline_active_turn(ACTIVE_TURN_QUOTA_SCREEN) is True
    assert la.statusline_active_turn(QUOTA_SCREEN) is False
    assert la.composer_draft(DRAFT_QUOTA_SCREEN) is True
    assert la.composer_draft(QUOTA_SCREEN) is False

    # 2. End-to-End durch _run_autoswitch_phase3_bounces: darf niemals execute_bounce oder SIGTERM auslösen
    scenarios = [
        ("working", QUOTA_SCREEN, "uvicorn", "0A", True, None),
        ("unknown", QUOTA_SCREEN, "uvicorn", "0A", True, None),
        ("idle", QUOTA_SCREEN, "python3", "01", True, None),  # kein LISTEN -> active_work
        *[("idle", QUOTA_SCREEN, pname, "0A", True, None) for pname in protected_names],  # alle 8 geschützten Prozesse
        ("idle", QUOTA_SCREEN, "uvicorn", "0A", False, None),  # kein gesundes Zielkonto
        ("idle", DRAFT_QUOTA_SCREEN, "uvicorn", "0A", True, None),  # Composer-Entwurf
        ("idle", ACTIVE_TURN_QUOTA_SCREEN, "uvicorn", "0A", True, None),  # aktiver Turn (statusline_active_turn)
        ("idle", TASK_IDLE_SWITCH_SCREEN, "uvicorn", "0A", True, None),  # switch_epoch ohne Flag
        ("idle", QUOTA_SCREEN, "uvicorn", "0A", True, "mixed_descendants"),  # gemischt: Daemon + active_work
    ]

    for idx, (status, screen, proc_name, tcp_state, healthy_target, mode) in enumerate(scenarios, start=1):
        sub_proc = world.proc.parent / f"proc_neg_{idx}"
        sub_proc.mkdir(exist_ok=True)
        (sub_proc / "stat").write_text(f"btime {BTIME}\n", encoding="utf-8")
        monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(sub_proc))

        state_file = world.env.state / "blocked-stale.json"
        if state_file.exists():
            state_file.unlink()
        quotas_file = world.env.state / "quotas.json"
        if healthy_target:
            _setup_healthy_target(world)
        else:
            write_account(world.env.live, "acc2@example.com")
            (world.env.state / "accounts.json").write_text(
                json.dumps({
                    "version": 1,
                    "providers": {"agy": {"active_account": "acc2", "switch_epoch": SWITCH_EPOCH, "slots": []}},
                }),
                encoding="utf-8",
            )
            if quotas_file.exists():
                quotas_file.unlink()

        add_agy(sub_proc, 4300 + idx, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
        _write_proc_node(
            sub_proc, 6300 + idx, ppid=4300 + idx, name=proc_name, argv=[proc_name, "run"],
            age_s=360.0, cpu_s=0.1, socket_inode=str(30000 + idx), listen_state=tcp_state,
        )
        if mode == "mixed_descendants":
            _write_proc_node(
                sub_proc, 6400 + idx, ppid=4300 + idx, name="pytest", argv=["pytest", "-q"],
                age_s=360.0, cpu_s=0.1, socket_inode=str(40000 + idx), listen_state="01",
            )

        herdr = _Option2Herdr(
            [pane(status=status, pane_id="w1:p1")],
            proc=sub_proc,
            cwd=world.cwd,
            screens={"w1:p1": screen},
            agent_pids={"w1:p1": 4300 + idx},
        )
        monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
        monkeypatch.setattr(
            la,
            "_send_process_signal",
            lambda *_a, **_kw: pytest.fail(f"Signal darf im Negativfall {idx} nicht gesendet werden"),
        )
        monkeypatch.setattr(
            la,
            "execute_bounce",
            lambda *_a, **_kw: pytest.fail(f"Bounce darf im Negativfall {idx} nicht ausgeführt werden"),
        )

        bounces, summary = la._run_autoswitch_phase3_bounces(
            AD,
            current_switch_epoch=SWITCH_EPOCH,
            dry_run=False,
            no_bounce=False,
            max_bounces=2,
            quiet_recheck=0.0,
            herdr=herdr,
        )
        assert summary["executed"] == 0, f"Negativszenario {idx} hat unerwartet gebounced"
        assert all(b["status"] == "skipped" for b in bounces)


def test_cmd_auto_switch_no_healthy_target_blocks_daemon_auto_bounce(world, monkeypatch):
    """B-04 (REQ-04): Bei all_slots_exhausted in cmd_auto_switch greift niemals der Daemon-Auto-Bounce."""
    write_account(world.env.live, "acc1@example.com")
    (world.env.state / "accounts.json").write_text(
        json.dumps({
            "version": 1,
            "providers": {
                "agy": {
                    "active_account": "acc1",
                    "switch_epoch": SWITCH_EPOCH,
                    "slots": [
                        {"id": "acc1", "label": "acc1", "email": "acc1@example.com", "state": "active"},
                        {"id": "acc2", "label": "acc2", "email": "acc2@example.com", "state": "active"},
                    ],
                }
            },
        }),
        encoding="utf-8",
    )
    (world.env.state / "quotas.json").write_text(
        json.dumps({
            "updated_epoch": time.time(),
            "providers": {
                "agy": {
                    "active_account": "acc1",
                    "switch_epoch": SWITCH_EPOCH,
                    "accounts": [
                        {
                            "id": "acc1", "state": "active", "auth_state": "ok",
                            "lanes": {"gemini": {"weekly_pct": 0, "five_hour_pct": 0}},
                        },
                        {
                            "id": "acc2", "state": "active", "auth_state": "ok",
                            "lanes": {"gemini": {"weekly_pct": 1, "five_hour_pct": 1}},
                        },
                    ],
                }
            },
        }),
        encoding="utf-8",
    )
    add_agy(world.proc, 4401, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5401, ppid=4401, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="54001", listen_state="0A",
    )
    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": QUOTA_SCREEN},
        agent_pids={"w1:p1": 4401},
    )
    monkeypatch.setattr(
        la,
        "fetch_provider_status",
        lambda *_a, **_kw: json.loads((world.env.state / "quotas.json").read_text(encoding="utf-8")),
    )
    monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
    monkeypatch.setattr(la, "execute_bounce", lambda *_a, **_kw: pytest.fail("Kein Bounce ohne gesundes Zielkonto"))

    out = json.loads(la.cmd_auto_switch(AD, as_json=True, dry_run=False, quiet_recheck=0.0, herdr=herdr))
    assert out["decision"] == "all_slots_exhausted"
    assert out["bounce_summary"]["executed"] == 0


def test_guard_blockers_fail_closed_without_allow_daemon_bounce(world):
    """I-01 (REQ-03): guard_blockers sperrt ohne allow_daemon_bounce auch reine Daemons fail-closed."""
    _setup_healthy_target(world)
    add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20010", listen_state="0A",
    )
    blockers, details = la.guard_blockers(
        AD,
        pane(status="idle", pane_id="w1:p1"),
        root=world.proc,
        pid=4242,
        conversation=CONV_OLD,
        label="bauer",
        screen=TASK_IDLE_SWITCH_SCREEN,
        switch_epoch=SWITCH_EPOCH,
        reason="switch_epoch",
        allow_focused=False,
        source=None,
        allow_daemon_bounce=False,
    )
    assert "active_or_hung_descendant" in blockers
    assert details["daemon_bounce_approved"] is False
    assert details["descendant_classification"]["classification"] == "pure_idle_listener_daemon"


def test_cli_allow_daemon_bounce_flag_behavior(world, fake_chat, monkeypatch):
    """B-03 (REQ-03): --allow-daemon-bounce erlaubt switch_epoch-Bounce nur bei reinem idle_listener_daemon."""
    parser = la.build_parser()
    args_default = parser.parse_args(["bounce-stale", "agy", "w1:p1"])
    args_flag = parser.parse_args(["bounce-stale", "agy", "w1:p1", "--allow-daemon-bounce"])
    assert args_default.allow_daemon_bounce is False
    assert args_flag.allow_daemon_bounce is True

    _setup_healthy_target(world)
    add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20020", listen_state="0A",
    )
    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_SWITCH_SCREEN},
        agent_pids={"w1:p1": 4242},
    )

    # 1. Ohne Flag bei switch_epoch -> blockiert
    plan_no_flag = la.plan_bounce(AD, "w1:p1", herdr, reason="switch_epoch", allow_daemon_bounce=False)
    assert plan_no_flag["recommended_action"] == "herdr-mutter-kind"
    assert "active_or_hung_descendant" in plan_no_flag["blockers"]
    assert plan_no_flag["daemon_bounce_approved"] is False

    # 2. Mit Flag bei switch_epoch + reinem Daemon -> in_place_resume
    plan_with_flag = la.plan_bounce(AD, "w1:p1", herdr, reason="switch_epoch", allow_daemon_bounce=True)
    assert plan_with_flag["recommended_action"] == "in_place_resume"
    assert plan_with_flag["daemon_bounce_approved"] is True
    assert plan_with_flag["daemon_classification"]["classification"] == "pure_idle_listener_daemon"
    assert len(plan_with_flag["daemon_descendants"]) == 1

    # 3. Execute mit --allow-daemon-bounce --yes über cmd_bounce_stale
    sent_signals, fake_signal = _auto_kill_sigterm(world.proc)
    monkeypatch.setattr(la, "_send_process_signal", fake_signal)
    out = json.loads(
        la.cmd_bounce_stale(
            AD,
            SimpleNamespace(
                pane_id="w1:p1",
                dry_run=False,
                yes=True,
                conversation=None,
                cwd=None,
                model=None,
                force_pane=False,
                reason="switch_epoch",
                allow_focused=False,
                quelle=None,
                replay_msg_ids=[],
                allow_default_model=False,
                allow_large_db=False,
                allow_daemon_bounce=True,
                no_resume_prompt=False,
            ),
            herdr=herdr,
        )
    )
    assert out["status"] == "ok"
    assert out["drained_processes"] == 1
    assert (5201, signal.SIGTERM) in sent_signals
    wakeup_args = chat_args(fake_chat)
    assert "w1:p1" in wakeup_args
    assert any("uvicorn app:app" in arg for arg in wakeup_args)

    # 4. Auch mit --allow-daemon-bounce blockiert bei active_work (kein LISTEN-Socket)
    add_agy(world.proc, 4243, "w1:p2", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5202, ppid=4243, name="python3", argv=["python3", "job.py"],
        age_s=360.0, cpu_s=0.1, socket_inode="20021", listen_state="01",
    )
    herdr_work = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p2")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p2": EMPTY_SCREEN},
        agent_pids={"w1:p2": 4243},
    )
    plan_active = la.plan_bounce(AD, "w1:p2", herdr_work, reason="switch_epoch", allow_daemon_bounce=True)
    assert plan_active["recommended_action"] == "herdr-mutter-kind"
    assert "active_or_hung_descendant" in plan_active["blockers"]
    assert plan_active["daemon_bounce_approved"] is False
    assert plan_active["daemon_classification"]["classification"] == "active_work"

    # 5. Auch mit --allow-daemon-bounce blockiert bei working oder Composer-Entwurf
    _write_proc_node(
        world.proc, 5203, ppid=4243, name="uvicorn", argv=["uvicorn", "ok:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20022", listen_state="0A",
    )
    herdr_busy = _Option2Herdr(
        [pane(status="working", pane_id="w1:p2")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p2": DRAFT_QUOTA_SCREEN},
        agent_pids={"w1:p2": 4243},
    )
    plan_busy = la.plan_bounce(AD, "w1:p2", herdr_busy, reason="switch_epoch", allow_daemon_bounce=True)
    assert plan_busy["recommended_action"] == "herdr-mutter-kind"
    assert "active_or_hung_descendant" in plan_busy["blockers"]
    assert plan_busy["daemon_bounce_approved"] is False


def test_execute_bounce_aborts_if_active_child_spawns_after_plan(world, monkeypatch):
    """Fail-closed Nachprüfung in execute_bounce: neuer active_work-Nachfahre nach Plan stoppt vor Kill & /exit."""
    _setup_healthy_target(world)
    add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20099", listen_state="0A",
    )
    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_SWITCH_SCREEN},
        agent_pids={"w1:p1": 4242},
    )
    plan = la.plan_bounce(AD, "w1:p1", herdr, reason="switch_epoch", allow_daemon_bounce=True)
    assert plan["recommended_action"] == "in_place_resume"
    assert plan["daemon_bounce_approved"] is True

    # Nach Plan-Erstellung spawnt plötzlich ein ungeschützter active_work-Prozess ohne LISTEN-Socket.
    _write_proc_node(
        world.proc, 5299, ppid=4242, name="pytest", argv=["pytest", "-q"],
        age_s=10.0, cpu_s=1.0, socket_inode="20100", listen_state="01",
    )
    monkeypatch.setattr(
        la,
        "_send_process_signal",
        lambda *_a, **_kw: pytest.fail("Daemon darf bei fail-closed-Abbruch nicht beendet werden"),
    )
    with pytest.raises(la.CliError, match="Live-Vorbedingung verletzt"):
        la.execute_bounce(AD, plan, herdr)
    assert herdr.calls == []


def test_execute_bounce_allow_daemon_bounce_switch_epoch_4c_and_post_kill_recheck(world, fake_chat, monkeypatch):
    """F1 + F3: execute_bounce prüft in 4c Screen-Ruhe + pure_idle_listener_daemon und nach Daemon-Stopp erneut _fresh_blockers."""
    _setup_healthy_target(world)

    # 1. F1 Positivpfad: quiet_recheck_s > 0 bei reason='switch_epoch' mit alterndem idle_listener_daemon
    add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app.main:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20101", listen_state="0A",
    )
    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_SWITCH_SCREEN},
        agent_pids={"w1:p1": 4242},
    )
    plan = la.plan_bounce(AD, "w1:p1", herdr, reason="switch_epoch", allow_daemon_bounce=True)
    assert plan["recommended_action"] == "in_place_resume"
    assert plan["daemon_bounce_approved"] is True
    assert plan["daemon_classification"]["classification"] == "pure_idle_listener_daemon"

    sent_signals, fake_signal = _auto_kill_sigterm(world.proc)
    monkeypatch.setattr(la, "_send_process_signal", fake_signal)
    monkeypatch.setattr(la, "QUIET_RECHECK_S", 0.01)
    out = json.loads(
        la.cmd_bounce_stale(
            AD,
            SimpleNamespace(
                pane_id="w1:p1",
                dry_run=False,
                yes=True,
                conversation=None,
                cwd=None,
                model=None,
                force_pane=False,
                reason="switch_epoch",
                allow_focused=False,
                quelle=None,
                replay_msg_ids=[],
                allow_default_model=False,
                allow_large_db=False,
                allow_daemon_bounce=True,
                no_resume_prompt=False,
            ),
            herdr=herdr,
        )
    )
    assert out["status"] == "ok"
    assert out["drained_processes"] == 1
    assert (5201, signal.SIGTERM) in sent_signals
    assert any(cmd == "/exit" for _, cmd in herdr.calls)
    assert "w1:p1" in chat_args(fake_chat)

    # 2. F1 Negativpfade: Bildschirmänderung in 4c trotz daemon_bounce_approved bricht vor Kill & /exit ab
    #    (für switch_epoch sowie explizit für quota_reached und auth_401 mit allow_daemon_bounce=True).
    class _ChangingScreenHerdr(_Option2Herdr):
        def __init__(self, *a, base_screen: str, **kw):
            super().__init__(*a, **kw)
            self._base_screen = base_screen
            self._screen_reads = 0

        def screen_text(self, pane_id: str) -> str:
            self._screen_reads += 1
            if self._screen_reads >= 4:
                return self._base_screen + "\nNeue Ausgabe während 4c\n"
            return super().screen_text(pane_id)

    for fail_idx, (case_name, fail_reason, fail_screen, fail_source) in enumerate(
        [
            ("screen_changed_4c", "switch_epoch", TASK_IDLE_SWITCH_SCREEN, None),
            ("quota_reached_allow_daemon_bounce_4c_fail", "quota_reached", TASK_IDLE_QUOTA_SCREEN, "auto_switch"),
            ("auth_401_allow_daemon_bounce_4c_fail", "auth_401", AUTH_401_SCREEN, "auto_switch"),
        ],
        start=1,
    ):
        if herdr.marker is not None and herdr.marker.exists():
            herdr.marker.unlink()
        sub_proc_screen = world.proc.parent / f"proc_f1_{case_name}"
        sub_proc_screen.mkdir(exist_ok=True)
        (sub_proc_screen / "stat").write_text(f"btime {BTIME}\n", encoding="utf-8")
        monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(sub_proc_screen))
        agy_pid = 4243 + fail_idx
        daemon_pid = 5243 + fail_idx
        p_id = f"w1:p{1 + fail_idx}"
        add_agy(sub_proc_screen, agy_pid, p_id, conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
        _write_proc_node(
            sub_proc_screen, daemon_pid, ppid=agy_pid, name="uvicorn", argv=["uvicorn", "app:app"],
            age_s=360.0, cpu_s=0.1, socket_inode=str(20101 + fail_idx), listen_state="0A",
        )
        herdr_chg = _ChangingScreenHerdr(
            [pane(status="idle", pane_id=p_id)],
            proc=sub_proc_screen,
            cwd=world.cwd,
            screens={p_id: fail_screen},
            agent_pids={p_id: agy_pid},
            base_screen=fail_screen,
        )
        plan_chg = la.plan_bounce(
            AD, p_id, herdr_chg, reason=fail_reason, source=fail_source, allow_daemon_bounce=True, proc=sub_proc_screen
        )
        assert plan_chg["recommended_action"] == "in_place_resume"
        assert plan_chg["daemon_bounce_approved"] is True
        assert plan_chg["reason"] == fail_reason
        monkeypatch.setattr(
            la, "_send_process_signal", lambda *_a, _c=case_name, **_kw: pytest.fail(f"Kein SIGTERM bei 4c-Abbruch ({_c})")
        )
        with pytest.raises(la.CliError, match="Ruhenachweis nicht bestanden"):
            la.execute_bounce(AD, plan_chg, herdr_chg, proc=sub_proc_screen, quiet_recheck_s=0.0)
        assert herdr_chg.calls == []
        assert la.anti_loop_cooldown(p_id, SWITCH_EPOCH) == 0

    # 3. F3 Negativpfade: Nach Daemon-Stopp (_wait_statusline_settle_after_kill) verhindern
    #    Entwurf, Fokus-/Status-Wechsel oder neu gestarteter Nachfahre jedes /exit.
    for case_idx, mutation_mode in enumerate(
        ["post_kill_draft", "post_kill_status_working", "post_kill_focused", "post_kill_new_daemon"], start=1
    ):
        sub_proc_f3 = world.proc.parent / f"proc_f3_{case_idx}"
        sub_proc_f3.mkdir(exist_ok=True)
        (sub_proc_f3 / "stat").write_text(f"btime {BTIME}\n", encoding="utf-8")
        monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(sub_proc_f3))
        agy_pid = 4250 + case_idx
        daemon_pid = 5250 + case_idx
        f3_pane_id = f"w1:p{10 + case_idx}"
        add_agy(sub_proc_f3, agy_pid, f3_pane_id, conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
        _write_proc_node(
            sub_proc_f3, daemon_pid, ppid=agy_pid, name="uvicorn", argv=["uvicorn", "app:app"],
            age_s=360.0, cpu_s=0.1, socket_inode=str(20200 + case_idx), listen_state="0A",
        )
        herdr_f3 = _Option2Herdr(
            [pane(status="idle", pane_id=f3_pane_id)],
            proc=sub_proc_f3,
            cwd=world.cwd,
            screens={f3_pane_id: TASK_IDLE_SWITCH_SCREEN},
            agent_pids={f3_pane_id: agy_pid},
        )
        plan_f3 = la.plan_bounce(
            AD, f3_pane_id, herdr_f3, reason="switch_epoch", allow_daemon_bounce=True, proc=sub_proc_f3
        )
        assert plan_f3["daemon_bounce_approved"] is True
        _, sig_fn = _auto_kill_sigterm(sub_proc_f3)
        monkeypatch.setattr(la, "_send_process_signal", sig_fn)

        def _mutate_after_settle(
            _h, p_id, *, _mode=mutation_mode, _herdr=herdr_f3, _proc=sub_proc_f3, _agy=agy_pid, _idx=case_idx
        ):
            if _mode == "post_kill_draft":
                _herdr.screens[p_id] = "─" * 40 + "\n> neuer entwurf\n" + "─" * 40 + "\n? for shortcuts\n"
            elif _mode == "post_kill_status_working":
                _herdr.panes[0]["agent_status"] = "working"
            elif _mode == "post_kill_focused":
                _herdr.panes[0]["focused"] = True
            elif _mode == "post_kill_new_daemon":
                _write_proc_node(
                    _proc, 5350 + _idx, ppid=_agy, name="uvicorn", argv=["uvicorn", "respawn:app"],
                    age_s=360.0, cpu_s=0.1, socket_inode=str(20300 + _idx), listen_state="0A",
                )
            return True, "settled"

        monkeypatch.setattr(la, "_wait_statusline_settle_after_kill", _mutate_after_settle)
        with pytest.raises(la.CliError, match="kein /exit"):
            la.execute_bounce(AD, plan_f3, herdr_f3, proc=sub_proc_f3, quiet_recheck_s=0.0)
        assert herdr_f3.calls == [], f"F3-Mutation {mutation_mode} darf kein /exit auslösen"
        assert la.anti_loop_cooldown(f3_pane_id, SWITCH_EPOCH) == 0


def test_missing_daemon_policy_fails_closed_without_import_error(tmp_path, world, monkeypatch):
    """F2: Fehlendes llm_account_daemon_policy blockt Daemons fail-closed ohne ImportError; heal/status laufen."""
    _setup_healthy_target(world)

    # 1. Echter isolierter Import einer Kopie von llm_account.py ohne llm_account_daemon_policy.py daneben
    isolated_dir = tmp_path / "isolated_bin"
    isolated_dir.mkdir()
    isolated_script = isolated_dir / "llm_account.py"
    shutil.copy2(Path(TOOLS) / "llm_account.py", isolated_script)

    saved_sys_path = list(sys.path)
    saved_policy_mod = sys.modules.pop("llm_account_daemon_policy", None)
    saved_pkg_policy_mod = sys.modules.pop("tools.llm_account_daemon_policy", None)
    try:
        sys.path = [p for p in sys.path if Path(p or ".").resolve() != Path(TOOLS).resolve()]
        spec = importlib.util.spec_from_file_location("isolated_llm_account_f2", isolated_script)
        assert spec is not None and spec.loader is not None
        iso_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(iso_mod)

        assert iso_mod._load_daemon_policy() is None
        assert iso_mod.heal_preview(iso_mod.ADAPTERS["agy"]) == "would_sync_or_current"
        heal_out = iso_mod.cmd_heal(iso_mod.ADAPTERS["agy"])
        assert heal_out in {"current", "synced", "recovered_clobber"}
        status_out = json.loads(iso_mod.cmd_status(iso_mod.ADAPTERS["agy"], as_json=True, write_quotas=False))
        assert status_out["providers"]["agy"]["active_account"] == "acc2"

        add_agy(world.proc, 4242, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
        _write_proc_node(
            world.proc, 5201, ppid=4242, name="uvicorn", argv=["uvicorn", "app:app"],
            age_s=360.0, cpu_s=0.1, socket_inode="20401", listen_state="0A",
        )
        blockers_with_daemon, details_with_daemon = iso_mod.guard_blockers(
            iso_mod.ADAPTERS["agy"],
            pane(status="idle", pane_id="w1:p1"),
            root=world.proc,
            pid=4242,
            conversation=CONV_OLD,
            label="bauer",
            screen=TASK_IDLE_SWITCH_SCREEN,
            switch_epoch=SWITCH_EPOCH,
            reason="switch_epoch",
            allow_focused=False,
            source=None,
            allow_daemon_bounce=True,
        )
        assert "active_or_hung_descendant" in blockers_with_daemon
        assert details_with_daemon["daemon_bounce_approved"] is False
        assert details_with_daemon["descendant_classification"]["classification"] == "active_work"
        assert details_with_daemon["descendant_classification"]["reasons"] == ["daemon_policy_unavailable"]

        # Ohne Nachfahren bleibt guard_blockers normal funktionsfähig
        conv_clean = "22222222-2222-4222-8222-222222222222"
        add_agy(world.proc, 4249, "w1:p9", conv=conv_clean, start_epoch=BTIME + 500, cwd=world.cwd)
        blockers_clean, details_clean = iso_mod.guard_blockers(
            iso_mod.ADAPTERS["agy"],
            pane(status="idle", pane_id="w1:p9"),
            root=world.proc,
            pid=4249,
            conversation=conv_clean,
            label="bauer",
            screen=EMPTY_SCREEN,
            switch_epoch=SWITCH_EPOCH,
            reason="switch_epoch",
            allow_focused=False,
            source=None,
            allow_daemon_bounce=False,
        )
        assert blockers_clean == []
        assert details_clean["descendant_classification"]["classification"] == "none"
    finally:
        sys.path = saved_sys_path
        sys.modules.pop("isolated_llm_account_f2", None)
        if saved_policy_mod is not None:
            sys.modules["llm_account_daemon_policy"] = saved_policy_mod
        if saved_pkg_policy_mod is not None:
            sys.modules["tools.llm_account_daemon_policy"] = saved_pkg_policy_mod

    # 2. In-Process-Prüfung über _load_daemon_policy -> None für auto-switch & execute_bounce
    monkeypatch.setattr(la, "_load_daemon_policy", lambda: None)
    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_QUOTA_SCREEN},
        agent_pids={"w1:p1": 4242},
    )
    with monkeypatch.context() as mp:
        mp.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
        mp.setattr(la, "execute_bounce", lambda *_a, **_kw: pytest.fail("Kein Daemon-Bounce ohne Policy-Modul"))
        bounces, summary = la._run_autoswitch_phase3_bounces(
            AD,
            current_switch_epoch=SWITCH_EPOCH,
            dry_run=False,
            no_bounce=False,
            max_bounces=2,
            quiet_recheck=0.0,
            herdr=herdr,
        )
    assert summary["executed"] == 0
    assert bounces[0]["status"] == "skipped"
    assert "active_or_hung_descendant" in bounces[0]["blockers"]

    forged_plan = {
        "pane_id": "w1:p1",
        "tab_id": "w1:t1",
        "pid": 4242,
        "start_epoch": BTIME + 500,
        "switch_epoch": SWITCH_EPOCH,
        "reason": "switch_epoch",
        "source": None,
        "allow_focused": False,
        "conversation_id": CONV_OLD,
        "cwd": world.cwd,
        "model": MODEL,
        "recommended_action": "in_place_resume",
        "daemon_bounce_approved": True,
        "allow_daemon_bounce": True,
        "replay_msg_ids": [],
    }
    herdr_exec = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": EMPTY_SCREEN},
        agent_pids={"w1:p1": 4242},
    )
    with pytest.raises(la.CliError, match="Live-Vorbedingung verletzt|Daemon-Policy-Modul nicht verfügbar"):
        la.execute_bounce(AD, forged_plan, herdr_exec, proc=world.proc)
    assert herdr_exec.calls == []


def test_phase3_uses_fresh_plan_statusline_active_turn_over_stale_scan_screen(world, monkeypatch):
    """F1: Phase 3 nutzt frisches plan['statusline_active_turn'] statt veraltetem Candidate-Scan-Screen."""
    _setup_healthy_target(world)
    add_agy(world.proc, 4260, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5260, ppid=4260, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20501", listen_state="0A",
    )

    # 1. Direkte Prüfung von guard_blockers und plan_bounce auf statusline_active_turn
    _blockers_idle, details_idle = la.guard_blockers(
        AD,
        pane(status="idle", pane_id="w1:p1"),
        root=world.proc,
        pid=4260,
        conversation=CONV_OLD,
        label="bauer",
        screen=TASK_IDLE_QUOTA_SCREEN,
        switch_epoch=SWITCH_EPOCH,
        reason="quota_reached",
        allow_focused=False,
        source="auto_switch",
        allow_daemon_bounce=False,
    )
    assert details_idle["statusline_active_turn"] is False

    _blockers_active, details_active = la.guard_blockers(
        AD,
        pane(status="idle", pane_id="w1:p1"),
        root=world.proc,
        pid=4260,
        conversation=CONV_OLD,
        label="bauer",
        screen=ACTIVE_TURN_QUOTA_SCREEN,
        switch_epoch=SWITCH_EPOCH,
        reason="quota_reached",
        allow_focused=False,
        source="auto_switch",
        allow_daemon_bounce=False,
    )
    assert details_active["statusline_active_turn"] is True

    # 2. TOCTOU: Candidate-Scan sieht TASK_IDLE_QUOTA_SCREEN, plan_bounce sieht ACTIVE_TURN_QUOTA_SCREEN
    class _TurnStartedBeforePlanHerdr(_Option2Herdr):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._reads = 0

        def screen_text(self, pane_id: str) -> str:
            self._reads += 1
            if self._reads == 1:
                return TASK_IDLE_QUOTA_SCREEN
            return ACTIVE_TURN_QUOTA_SCREEN

    herdr = _TurnStartedBeforePlanHerdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_QUOTA_SCREEN},
        agent_pids={"w1:p1": 4260},
    )
    plan_check = la.plan_bounce(
        AD,
        "w1:p1",
        _Option2Herdr(
            [pane(status="idle", pane_id="w1:p1")],
            proc=world.proc,
            cwd=world.cwd,
            screens={"w1:p1": ACTIVE_TURN_QUOTA_SCREEN},
            agent_pids={"w1:p1": 4260},
        ),
        reason="quota_reached",
        source="auto_switch",
        proc=world.proc,
    )
    assert plan_check["statusline_active_turn"] is True
    assert "active_statusline" in plan_check["blockers"]

    monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
    monkeypatch.setattr(
        la,
        "_send_process_signal",
        lambda *_a, **_kw: pytest.fail("F1: Kein Kill bei aktivem Turn im frischen plan_bounce-Screen"),
    )
    monkeypatch.setattr(
        la,
        "execute_bounce",
        lambda *_a, **_kw: pytest.fail("F1: Kein Bounce bei aktivem Turn im frischen plan_bounce-Screen"),
    )

    bounces, summary = la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )
    assert summary["executed"] == 0
    assert len(bounces) == 1
    assert bounces[0]["status"] == "skipped"
    assert "active_statusline" in bounces[0]["blockers"]
    assert "active_turn" in (bounces[0].get("detail") or "")


@pytest.mark.parametrize(
    "mutation,expected_detail",
    [
        ("pane_missing", "pre_kill_pane_missing"),
        ("status_working", "pre_kill_pane_not_ready"),
        ("composer_draft", "pre_kill_composer_draft_or_unknown"),
        ("active_turn", "pre_kill_active_turn"),
        ("focused", "pre_kill_pane_focused"),
        ("focus_unknown", "pre_kill_focus_unbekannt"),
    ],
)
def test_attempt_drain_bounce_pre_kill_recheck_aborts_on_fresh_state_change(
    world, monkeypatch, mutation, expected_detail
):
    """F2: Frische Vor-Kill-Prüfung in _attempt_drain_bounce bricht vor Kill ab, wenn Pane sich ändert."""
    _setup_healthy_target(world)
    add_agy(world.proc, 4270, "w1:p1", conv=CONV_OLD, start_epoch=BTIME + 500, cwd=world.cwd)
    _write_proc_node(
        world.proc, 5270, ppid=4270, name="uvicorn", argv=["uvicorn", "app:app"],
        age_s=360.0, cpu_s=0.1, socket_inode="20601", listen_state="0A",
    )

    herdr = _Option2Herdr(
        [pane(status="idle", pane_id="w1:p1")],
        proc=world.proc,
        cwd=world.cwd,
        screens={"w1:p1": TASK_IDLE_QUOTA_SCREEN},
        agent_pids={"w1:p1": 4270},
    )

    orig_quiescent = la._check_descendants_quiescent

    def _mutate_during_quiescence(*args, **kwargs):
        res = orig_quiescent(*args, **kwargs)
        if mutation == "pane_missing":
            herdr.panes = []
        elif mutation == "status_working":
            herdr.panes = [pane(status="working", pane_id="w1:p1")]
        elif mutation == "composer_draft":
            herdr.screens["w1:p1"] = DRAFT_QUOTA_SCREEN
        elif mutation == "active_turn":
            herdr.screens["w1:p1"] = ACTIVE_TURN_QUOTA_SCREEN
        elif mutation == "focused":
            herdr.panes = [{**pane(status="idle", pane_id="w1:p1"), "focused": True}]
        elif mutation == "focus_unknown":
            herdr.panes = [{k: v for k, v in pane(status="idle", pane_id="w1:p1").items() if k != "focused"}]
        return res

    monkeypatch.setattr(la, "_check_descendants_quiescent", _mutate_during_quiescence)
    monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: (True, "sent"))
    monkeypatch.setattr(
        la,
        "_send_process_signal",
        lambda *_a, **_kw: pytest.fail(f"F2 ({mutation}): Kein SIGTERM/SIGKILL nach Vor-Kill-Abbruch"),
    )
    monkeypatch.setattr(
        la,
        "_terminate_descendants_safely",
        lambda *_a, **_kw: pytest.fail(f"F2 ({mutation}): _terminate_descendants_safely darf nicht laufen"),
    )
    monkeypatch.setattr(
        la,
        "execute_bounce",
        lambda *_a, **_kw: pytest.fail(f"F2 ({mutation}): Kein Bounce nach Vor-Kill-Abbruch"),
    )

    bounces, summary = la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )

    assert summary["executed"] == 0
    assert len(bounces) == 1
    assert bounces[0]["status"] == "skipped"
    assert expected_detail in (bounces[0].get("detail") or "")
    state = la._load_blocked_stale_state()
    assert "w1:p1" not in (state.get("pending_handover") or {})
