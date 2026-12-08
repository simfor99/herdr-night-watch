"""Regressionstests für den deterministischen 4-Schritte-Drain-Bounce in llm_account.py."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import llm_account


def _write_fake_proc(
    proc: Path,
    pid: int,
    *,
    ppid: int,
    name: str,
    argv: list[str],
    pgid: int = 0,
    utime_ticks: int = 10,
    stime_ticks: int = 0,
    start_ticks: int = 100,
    cwd: str | None = None,
    write_bytes: int | None = None,
    env: dict[str, str] | None = None,
) -> None:
    d = proc / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "status").write_text(f"Name:\t{name}\nState:\tS (sleeping)\nPPid:\t{ppid}\n", encoding="utf-8")
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    # fields[0..21] after ") ": state(0) ppid(1) pgrp(2) ... utime(11) stime(12) ... starttime(19)
    fields = ["S", str(ppid), str(pgid)] + ["0"] * 8 + [str(utime_ticks), str(stime_ticks)] + ["0"] * 6 + [str(start_ticks), "0", "0"]
    (d / "stat").write_text(f"{pid} ({name}) " + " ".join(fields) + "\n", encoding="utf-8")
    if cwd is not None:
        link = d / "cwd"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(cwd, link)
    if write_bytes is not None:
        (d / "io").write_text(f"read_bytes: 0\nwrite_bytes: {write_bytes}\n", encoding="utf-8")
    if env is not None:
        (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    proc = tmp_path / "proc"
    proc.mkdir()
    btime = int(time.time()) - 10_000
    (proc / "stat").write_text(f"btime {btime}\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(proc))
    monkeypatch.setenv("LLM_ACCOUNTS_DIR", str(state))
    monkeypatch.setattr(llm_account, "DRAIN_QUIESCENCE_SAMPLE_S", 0.0)
    return SimpleNamespace(proc=proc, state=state, btime=btime)


def test_find_active_descendants_cuts_harness_infra_subtree_and_reads_metadata(fake_env, tmp_path):
    app_dir = tmp_path / "okr-app"
    app_dir.mkdir()
    _write_fake_proc(fake_env.proc, 1000, ppid=1, name="agy", argv=["agy"], pgid=1000, start_ticks=100)
    # MCP server (harness infra) + child under MCP -> entire subtree must be ignored!
    _write_fake_proc(fake_env.proc, 1001, ppid=1000, name="mcp-server", argv=["mcp-server"], pgid=1001, start_ticks=110)
    _write_fake_proc(fake_env.proc, 1002, ppid=1001, name="python3", argv=["python3", "helper.py"], pgid=1001, start_ticks=120)
    # Real background server
    _write_fake_proc(
        fake_env.proc,
        2000,
        ppid=1000,
        name="uvicorn",
        argv=["uvicorn", "app.main:app", "--port", "8000"],
        pgid=2000,
        start_ticks=200,
        cwd=str(app_dir),
        write_bytes=4096,
    )

    desc = llm_account.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    assert [d["pid"] for d in desc] == [2000]
    assert desc[0]["cwd"] == str(app_dir)
    assert desc[0]["pgid"] == 2000
    assert desc[0]["start_ticks"] == 200
    assert desc[0]["io_write_bytes"] == 4096


def test_quiescence_rejects_protected_young_cpu_and_io_active_and_accepts_idle_server(fake_env):
    _write_fake_proc(fake_env.proc, 1000, ppid=1, name="agy", argv=["agy"], pgid=1000, start_ticks=100)
    # 1. Protected process via argv[1] (python3 .../subagent-dispatch)
    _write_fake_proc(
        fake_env.proc,
        2001,
        ppid=1000,
        name="python3",
        argv=["python3", "/home/simon/projects/subagent-dispatcher/subagent-dispatch", "--route", "complex"],
        pgid=2001,
        start_ticks=100,
    )
    desc = llm_account.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    ok, reason = llm_account._check_descendants_quiescent(fake_env.proc, 1000, desc, sample_s=0.0)
    assert not ok
    assert reason.startswith("protected_process:")

    # 2. Idle old uvicorn server -> quiescent
    (fake_env.proc / "2001" / "status").write_text("Name:\tZ\nState:\tZ (zombie)\nPPid:\t1000\n", encoding="utf-8")
    _write_fake_proc(
        fake_env.proc,
        2002,
        ppid=1000,
        name="uvicorn",
        argv=["uvicorn", "app.main:app"],
        pgid=2002,
        utime_ticks=50,
        start_ticks=100,
        write_bytes=1024,
    )
    desc2 = llm_account.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    ok2, reason2 = llm_account._check_descendants_quiescent(fake_env.proc, 1000, desc2, sample_s=0.0)
    assert ok2 and reason2 == "quiescent"

    # 3. IO-active server -> rejected
    desc_before = list(desc2)
    _write_fake_proc(
        fake_env.proc,
        2002,
        ppid=1000,
        name="uvicorn",
        argv=["uvicorn", "app.main:app"],
        pgid=2002,
        utime_ticks=50,
        start_ticks=100,
        write_bytes=9999,
    )
    ok3, reason3 = llm_account._check_descendants_quiescent(fake_env.proc, 1000, desc_before, sample_s=0.0)
    assert not ok3 and reason3 == "descendant_io_active"


def test_terminate_descendants_pgid_guard_and_pid_reuse_protection(fake_env, monkeypatch):
    _write_fake_proc(fake_env.proc, 1000, ppid=1, name="agy", argv=["agy"], pgid=1000, start_ticks=100)
    # 1. Child with pgid=0 (must NEVER call os.kill(-0, ...))
    _write_fake_proc(fake_env.proc, 2010, ppid=1000, name="uvicorn", argv=["uvicorn"], pgid=0, start_ticks=200)
    # 2. Child with foreign pgid=2020 (MAY call os.kill(-2020, ...))
    _write_fake_proc(fake_env.proc, 2020, ppid=1000, name="node", argv=["node", "srv.js"], pgid=2020, start_ticks=210)
    # 3. Child with pgid == agy_pgid (1000): must NEVER call os.kill(-1000, ...), only single-PID signal
    _write_fake_proc(fake_env.proc, 2040, ppid=1000, name="uvicorn", argv=["uvicorn", "same_pgid"], pgid=1000, start_ticks=240)
    # 4. Child with pgid == 1: must NEVER call os.kill(-1, ...), only single-PID signal
    _write_fake_proc(fake_env.proc, 2050, ppid=1000, name="uvicorn", argv=["uvicorn", "init_pgid"], pgid=1, start_ticks=250)
    # 5. PID-reuse case: snapshot recorded PID 2030 with start_ticks=230, but /proc/2030 is now a foreign process (ppid=1, start_ticks=999, pgid=2030)
    _write_fake_proc(fake_env.proc, 2030, ppid=1, name="foreign", argv=["foreign"], pgid=2030, start_ticks=999)

    verified_snapshot = llm_account.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    verified_snapshot.append({
        "pid": 2030,
        "age_s": 500.0,
        "cpu_s": 0.0,
        "cmd": "uvicorn stale_pid",
        "cwd": "/tmp",
        "pgid": 2030,
        "start_ticks": 230,
        "io_write_bytes": 0,
        "name": "uvicorn",
        "argv": ["uvicorn", "stale_pid"],
    })

    sent: list[tuple[int, int]] = []

    def fake_send(target: int, sig: int) -> bool:
        sent.append((target, sig))
        if target in {2010, 2020, 2040, 2050} and sig == signal.SIGTERM:
            # Simulate clean exit of all real child processes
            (fake_env.proc / str(target) / "status").write_text("Name:\tx\nState:\tZ\nPPid:\t1000\n", encoding="utf-8")
        return True

    monkeypatch.setattr(llm_account, "_send_process_signal", fake_send)
    cleared, snap = llm_account._terminate_descendants_safely(
        fake_env.proc, 1000, verified_descendants=verified_snapshot, term_wait_s=0.2, poll_s=0.01
    )
    assert cleared is True
    assert {s["pid"] for s in snap} == {2010, 2020, 2030, 2040, 2050}
    # PGID guards: never signal 0, -1, or agy's own PGID (-1000)
    assert (0, signal.SIGTERM) not in sent
    assert (-1, signal.SIGTERM) not in sent
    assert (-1000, signal.SIGTERM) not in sent
    # Foreign PGID (-2020) and individual real child PIDs ARE signaled
    assert (-2020, signal.SIGTERM) in sent
    assert (2010, signal.SIGTERM) in sent
    assert (2020, signal.SIGTERM) in sent
    assert (2040, signal.SIGTERM) in sent
    assert (2050, signal.SIGTERM) in sent
    # PID-reuse guard: reused PID 2030 (and its PGID -2030) must NEVER receive any signal
    assert all(target not in {2030, -2030} for target, _sig in sent)


def test_flush_pending_handovers_only_flushes_handover_pending_not_bounce_failed(fake_env, monkeypatch):
    now = time.time()
    state = llm_account._empty_blocked_stale_state()
    state["pending_handover"]["w6GZ:p2"] = {
        "status": "handover_pending",
        "conversation_id": "conv-1",
        "old_pid": 1000,
        "new_pid": 1001,
        "switch_epoch": now - 60.0,
        "target_slot": "acc2",
        "cwd": "/tmp",
        "stopped_processes": [{"pid": 2000, "cmd": "uvicorn app.main:app", "cwd": "/tmp", "age_s": 500.0}],
        "created_at": now - 10.0,
    }
    state["pending_handover"]["w9XX:p1"] = {
        "status": "bounce_failed",
        "conversation_id": "conv-2",
        "old_pid": 3000,
        "new_pid": None,
        "switch_epoch": now - 60.0,
        "target_slot": "acc2",
        "cwd": "/tmp",
        "stopped_processes": [{"pid": 4000, "cmd": "vite", "cwd": "/tmp", "age_s": 500.0}],
        "created_at": now - 10.0,
    }
    llm_account._save_blocked_stale_state(state)

    delivered: list[tuple[str, str]] = []

    def fake_send_msg(target: str, text: str, **kw):
        delivered.append((target, text))
        return True, "sent"

    monkeypatch.setattr(llm_account, "_send_herdr_message", fake_send_msg)
    count = llm_account._flush_pending_handovers_if_any()
    assert count == 1
    assert [d[0] for d in delivered] == ["w6GZ:p2"]
    assert "uvicorn app.main:app" in delivered[0][1]

    after = llm_account._load_blocked_stale_state()
    assert "w6GZ:p2" not in after["pending_handover"]
    assert after["pending_handover"]["w9XX:p1"]["status"] == "bounce_failed"


def test_is_old_account_dead_handles_none_five_hour_and_threshold():
    adapter = llm_account.AgyAdapter()
    reg_block = {
        "active_account": "acc2",
        "previous_account": "acc1",
        "previous_switch_epoch": 1000.0,
        "switch_epoch": 2000.0,
    }
    stale = {"pane_id": "w6GZ:p2", "pid": 1000, "start_epoch": 1500.0}
    # 1. Untouched slot: five_hour_pct is None, weekly is 80 -> NOT dead!
    snap_alive = {
        "providers": {
            "agy": {
                "accounts": [
                    {"id": "acc1", "auth_state": "ok", "lanes": {"gemini": {"weekly_pct": 80, "five_hour_pct": None}}}
                ]
            }
        }
    }
    assert llm_account._is_old_account_dead("switch_epoch", stale, reg_block, snap_alive, adapter) is False

    # 2. Weekly <= 2 % -> DEAD!
    snap_dead = {
        "providers": {
            "agy": {
                "accounts": [
                    {"id": "acc1", "auth_state": "ok", "lanes": {"gemini": {"weekly_pct": 2, "five_hour_pct": None}}}
                ]
            }
        }
    }
    assert llm_account._is_old_account_dead("switch_epoch", stale, reg_block, snap_dead, adapter) is True

    # 3. quota_reached on screen -> always DEAD!
    assert llm_account._is_old_account_dead("quota_reached", stale, reg_block, snap_alive, adapter) is True


def test_4step_drain_grace_then_kill_then_bounce_with_handover(fake_env, monkeypatch):
    _write_fake_proc(fake_env.proc, 1000, ppid=1, name="agy", argv=["agy", "--conversation", "conv-313"], pgid=1000, start_ticks=100)
    _write_fake_proc(
        fake_env.proc,
        2000,
        ppid=1000,
        name="uvicorn",
        argv=["uvicorn", "app.main:app", "--port", "8000"],
        pgid=2000,
        start_ticks=100,
        write_bytes=512,
    )

    adapter = llm_account.AgyAdapter()
    stale = {"pane_id": "w6GZ:p2", "pid": 1000, "start_epoch": 1500.0}
    reg_block = {"active_account": "acc2", "previous_account": "acc1", "previous_switch_epoch": 1000.0}
    quotas_alive = {
        "providers": {
            "agy": {
                "accounts": [
                    {"id": "acc1", "auth_state": "ok", "lanes": {"gemini": {"weekly_pct": 20, "five_hour_pct": 50}}}
                ]
            }
        }
    }
    desc = llm_account.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    blocked_plan = {
        "pane_id": "w6GZ:p2",
        "pid": 1000,
        "conversation_id": "conv-313",
        "cwd": "/tmp",
        "tab_label": "#313 · OKR-Zeiterfassung",
        "recommended_action": "herdr-mutter-kind",
        "blockers": ["active_or_hung_descendant", "active_statusline"],
        "active_descendants": desc,
        "live_blockers": [],
    }
    ready_plan = {
        **blocked_plan,
        "recommended_action": "in_place_resume",
        "blockers": [],
        "active_descendants": [],
        "large_db_warning": False,
    }
    blocked_state = llm_account._empty_blocked_stale_state()
    messages: list[tuple[str, str]] = []

    def fake_send_msg(target: str, text: str, **kw):
        messages.append((target, text))
        return True, "sent"

    class FakeHerdr:
        def pane_list(self):
            return [{"pane_id": "w6GZ:p2", "agent_status": "idle"}]

        def screen_text(self, pane_id: str):
            return "> \n? for shortcuts\n"

    monkeypatch.setattr(llm_account, "_send_herdr_message", fake_send_msg)
    monkeypatch.setattr(llm_account, "_focused_idle_settled", lambda *a, **kw: (False, 0.0))

    # Step 1: Old account alive -> announces 3-minute grace window
    outcome1, payload1 = llm_account._attempt_drain_bounce(
        adapter,
        herdr_cli=FakeHerdr(),
        proc=fake_env.proc,
        pane_id="w6GZ:p2",
        stale=stale,
        plan=blocked_plan,
        screen="> \n● [12:50:26] run.sh running\n? for shortcuts · 1 task(s)\n",
        detected_reason="switch_epoch",
        current_switch_epoch=2000.0,
        quiet_recheck=0.0,
        role_maps=None,
        blocked_state=blocked_state,
        remaining_s_fn=lambda: 100.0,
        reg_block=reg_block,
        quotas_snap=quotas_alive,
    )
    assert outcome1 == "skipped"
    assert payload1["detail"] == "drain_grace_announced"
    assert len(messages) == 1 and messages[0][0] == "w6GZ:p2"
    assert "3 Minuten" in messages[0][1]

    # Step 1b: Within grace window -> waits without re-sending
    outcome2, payload2 = llm_account._attempt_drain_bounce(
        adapter,
        herdr_cli=FakeHerdr(),
        proc=fake_env.proc,
        pane_id="w6GZ:p2",
        stale=stale,
        plan=blocked_plan,
        screen="> \n",
        detected_reason="switch_epoch",
        current_switch_epoch=2000.0,
        quiet_recheck=0.0,
        role_maps=None,
        blocked_state=blocked_state,
        remaining_s_fn=lambda: 100.0,
        reg_block=reg_block,
        quotas_snap=quotas_alive,
    )
    assert outcome2 == "skipped"
    assert payload2["detail"] == "drain_grace_waiting"
    assert len(messages) == 1

    # Step 2-4: After 3 minutes -> kills uvicorn, replans, executes bounce with handover wakeup_text
    blocked_state["drain_announcements"]["w6GZ:p2"]["announced_at"] -= 200.0
    killed: list[tuple[int, int]] = []

    def fake_kill(target: int, sig: int) -> bool:
        killed.append((target, sig))
        if target == 2000:
            (fake_env.proc / "2000" / "status").write_text("Name:\tu\nState:\tZ\nPPid:\t1000\n", encoding="utf-8")
        return True

    bounce_calls: list[dict] = []

    def fake_execute_bounce(ad, pl, hd, **kw):
        bounce_calls.append({"plan": pl, "kw": kw})
        return {"status": "ok", "new_pid": 9999, "stage": "start", "wakeup_sent": True, "wakeup_status": "working_seen"}

    monkeypatch.setattr(llm_account, "_send_process_signal", fake_kill)
    monkeypatch.setattr(llm_account, "plan_bounce", lambda *a, **kw: ready_plan)
    monkeypatch.setattr(llm_account, "execute_bounce", fake_execute_bounce)

    outcome3, payload3 = llm_account._attempt_drain_bounce(
        adapter,
        herdr_cli=FakeHerdr(),
        proc=fake_env.proc,
        pane_id="w6GZ:p2",
        stale=stale,
        plan=blocked_plan,
        screen="> \n",
        detected_reason="switch_epoch",
        current_switch_epoch=2000.0,
        quiet_recheck=0.0,
        role_maps=None,
        blocked_state=blocked_state,
        remaining_s_fn=lambda: 100.0,
        reg_block=reg_block,
        quotas_snap=quotas_alive,
    )
    assert outcome3 == "bounced"
    assert payload3["status"] == "ok"
    assert payload3["drained_processes"] == 1
    assert (2000, signal.SIGTERM) in killed
    assert len(bounce_calls) == 1
    assert bounce_calls[0]["kw"]["resume_prompt"] is True
    assert "uvicorn app.main:app" in bounce_calls[0]["kw"]["wakeup_text"]
    assert "w6GZ:p2" not in blocked_state["pending_handover"]
    assert "w6GZ:p2" not in blocked_state["drain_announcements"]
