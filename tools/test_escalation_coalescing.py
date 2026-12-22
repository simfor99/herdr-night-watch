"""Regressionstests für das Epoch-Coalescing und die Idempotenz von nr1-Eskalationen."""

# ruff: noqa: F811  (pytest-Fixtures werden aus test_bounce_stale/test_llm_account importiert)

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import llm_account as la  # noqa: E402
from test_bounce_stale import BTIME, add_agy, world  # noqa: E402,F401
from test_llm_account import env  # noqa: E402,F401

AD = la.ADAPTERS["agy"]
SWITCH_EPOCH = float(BTIME + 500)
QUOTA_SCREEN = "> \nIndividual quota reached. Please upgrade.\n? for shortcuts\n"


@pytest.fixture(autouse=True)
def _isolate_phase3(tmp_path, monkeypatch):
    rollen_path = tmp_path / "rollen.json"
    rollen_path.write_text(json.dumps({"rollen": {"nr1": {"pane_id": "w0:p0"}}}), encoding="utf-8")
    monkeypatch.setenv("HERDR_ROLLEN_PATH", str(rollen_path))
    monkeypatch.setattr(la, "_load_hugo_role_maps_checked", lambda: (({}, {}, ()), None))
    monkeypatch.setattr(la, "_focused_idle_settled", lambda *_a, **_kw: (False, 0.0))


class _BatchHerdr:
    def __init__(self, labels: dict[str, str], screens: dict[str, str], statuses: dict[str, str] | None = None):
        self.labels = labels
        self.screens = screens
        self.statuses = statuses or {}

    def pane_list(self):
        return [
            {
                "pane_id": pid,
                "tab_id": f"t-{pid}",
                "focused": False,
                "agent_status": self.statuses.get(pid, "idle"),
            }
            for pid in self.screens
        ]

    def tab_label(self, tab_id):
        return self.labels.get(tab_id, "bauer")

    def screen_text(self, pane_id):
        return self.screens[pane_id]


def _setup_10_panes(world):
    labels: dict[str, str] = {}
    screens: dict[str, str] = {}
    for idx in range(1, 11):
        pid = f"w1:p{idx}"
        add_agy(world.proc, 4100 + idx, pid, conv=None, start_epoch=BTIME + 10 + idx, cwd=world.cwd)
        labels[f"t-{pid}"] = f"#{idx} Pane"
        screens[pid] = QUOTA_SCREEN
    return labels, screens


def test_phase3_coalesces_10_blocked_panes_into_single_digest_and_deduplicates_epoch(world, monkeypatch):
    labels, screens = _setup_10_panes(world)
    herdr = _BatchHerdr(labels, screens)

    def _fake_plan(_adapter, pane_id, _herdr, **_kw):
        if int(pane_id.split(":p")[1]) % 2 == 0:
            return {
                "pane_id": pane_id,
                "pid": 4100,
                "tab_label": labels[f"t-{pane_id}"],
                "recommended_action": "herdr-mutter-kind",
                "blockers": [],
                "live_blockers": ["Pane nicht bereit (agent_status 'working')"],
                "active_descendants": [],
                "pane_status": "working",
                "cwd": world.cwd,
                "role_profile": "bauer",
                "large_db_warning": False,
            }
        return {
            "pane_id": pane_id,
            "pid": 4100,
            "tab_label": labels[f"t-{pane_id}"],
            "recommended_action": "herdr-mutter-kind",
            "blockers": ["conversation_uuid_collision"],
            "live_blockers": [],
            "active_descendants": [],
            "pane_status": "idle",
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        }

    sent: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(la, "plan_bounce", _fake_plan)
    monkeypatch.setattr(la, "execute_bounce", lambda *_a, **_kw: pytest.fail("blockierte Panes dürfen nicht gebounct werden"))
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **kw: sent.append((t, msg, kw)) or (True, "sent"))

    bounces1, summary1 = la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )

    assert summary1["stale_count"] == 10
    assert summary1["executed"] == 0
    assert all(b["status"] == "skipped" for b in bounces1)
    assert len(sent) == 1
    target, digest, kw = sent[0]
    assert target == "nr1"
    assert kw["betreff"] == la.DRAIN_ESCALATION_BETREFF
    assert kw.get("no_ring") is True
    assert not kw.get("direkt")
    assert "10 blockierte Alt-Panes" in digest
    for idx in range(1, 11):
        assert f"w1:p{idx}" in digest
        assert f"#{idx} Pane" in digest

    state = la._load_blocked_stale_state()
    assert la._is_epoch_escalated(state, SWITCH_EPOCH) is True
    assert len(state["blocked"]) == 10
    assert all(info["escalated_at"] is not None for info in state["blocked"].values())

    # Zweiter Aufruf in derselben Epoche (sogar mit einer weiteren blockierten Pane) -> 0 weitere Briefe.
    add_agy(world.proc, 4199, "w1:p11", conv=None, start_epoch=BTIME + 99, cwd=world.cwd)
    labels["t-w1:p11"] = "#11 Pane"
    screens["w1:p11"] = QUOTA_SCREEN
    sent.clear()

    bounces2, summary2 = la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )

    assert summary2["stale_count"] == 11
    assert len(bounces2) == 11
    assert sent == []
    assert "w1:p11" in la._load_blocked_stale_state()["blocked"]


def test_new_switch_epoch_allows_new_coalesced_digest(world, monkeypatch):
    labels, screens = _setup_10_panes(world)
    herdr = _BatchHerdr(labels, screens)
    monkeypatch.setattr(
        la,
        "plan_bounce",
        lambda _a, pid, _h, **_kw: {
            "pane_id": pid,
            "pid": 4100,
            "tab_label": labels[f"t-{pid}"],
            "recommended_action": "herdr-mutter-kind",
            "blockers": ["composer_draft"],
            "live_blockers": [],
            "active_descendants": [],
            "pane_status": "idle",
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        },
    )
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert len(sent) == 1

    # Neue Kontowechsel-Epoche -> genau 1 neuer Sammelbericht
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH + 600.0, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert len(sent) == 2
    assert f"Epoche {int(SWITCH_EPOCH + 600.0)}" in sent[1][1]


def test_failed_digest_send_does_not_mark_epoch_so_next_run_retries(world, monkeypatch):
    labels, screens = _setup_10_panes(world)
    herdr = _BatchHerdr(labels, screens)
    monkeypatch.setattr(
        la,
        "plan_bounce",
        lambda _a, pid, _h, **_kw: {
            "pane_id": pid,
            "pid": 4100,
            "tab_label": labels[f"t-{pid}"],
            "recommended_action": "herdr-mutter-kind",
            "blockers": ["composer_draft"],
            "live_blockers": [],
            "active_descendants": [],
            "pane_status": "idle",
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        },
    )
    attempts = 0

    def _flaky_send(target, msg, **_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return False, "send_failed: exit 1"
        return True, "sent"

    monkeypatch.setattr(la, "_send_herdr_message", _flaky_send)

    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert attempts == 1
    state_after_fail = la._load_blocked_stale_state()
    assert la._is_epoch_escalated(state_after_fail, SWITCH_EPOCH) is False
    assert all(info["escalated_at"] is None for info in state_after_fail["blocked"].values())

    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert attempts == 2
    assert la._is_epoch_escalated(la._load_blocked_stale_state(), SWITCH_EPOCH) is True

    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert attempts == 2


def test_phase3_coalesces_drain_failures_and_blocked_panes_into_one_digest(world, monkeypatch):
    labels: dict[str, str] = {}
    screens: dict[str, str] = {}
    for idx in range(1, 7):
        pid = f"w1:p{idx}"
        add_agy(world.proc, 4200 + idx, pid, conv=None, start_epoch=BTIME + 10 + idx, cwd=world.cwd)
        labels[f"t-{pid}"] = f"#{idx} Worker"
        screens[pid] = QUOTA_SCREEN
    herdr = _BatchHerdr(labels, screens)

    # Ein bereits abgelaufener killing-Eintrag derselben Epoche in pending_handover
    now = time.time()
    pre_state = la._empty_blocked_stale_state()
    pre_state["pending_handover"]["w9:p9"] = {
        "status": "killing",
        "conversation_id": "conv-9",
        "old_pid": 9900,
        "new_pid": None,
        "switch_epoch": SWITCH_EPOCH,
        "target_slot": "acc2",
        "cwd": world.cwd,
        "stopped_processes": [{"pid": 9901, "cmd": "vite", "cwd": world.cwd, "age_s": 400.0}],
        "created_at": now - 400.0,
    }
    la._save_blocked_stale_state(pre_state)

    def _fake_plan(_adapter, pane_id, _herdr, **_kw):
        idx = int(pane_id.split(":p")[1])
        if idx <= 3:
            return {
                "pane_id": pane_id,
                "pid": 4200 + idx,
                "tab_label": labels[f"t-{pane_id}"],
                "recommended_action": "herdr-mutter-kind",
                "blockers": ["active_or_hung_descendant"],
                "live_blockers": [],
                "active_descendants": [{"pid": 5200 + idx, "cmd": "pytest", "cwd": world.cwd, "age_s": 300.0}],
                "pane_status": "idle",
                "cwd": world.cwd,
                "role_profile": "bauer",
                "large_db_warning": False,
            }
        return {
            "pane_id": pane_id,
            "pid": 4200 + idx,
            "tab_label": labels[f"t-{pane_id}"],
            "recommended_action": "herdr-mutter-kind",
            "blockers": [],
            "live_blockers": ["Pane nicht bereit (agent_status 'working')"],
            "active_descendants": [],
            "pane_status": "working",
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        }

    def _fake_drain(_adapter, *, pane_id, plan, pending_escalations=None, **_kw):
        la._escalate_drain_failure_to_nr1(
            pane_id,
            plan.get("tab_label"),
            plan.get("active_descendants") or [],
            "replan_blocked:active_statusline",
            plan.get("cwd"),
            pending_escalations=pending_escalations,
        )
        return "skipped", {"pane_id": pane_id, "pid": plan["pid"], "status": "skipped", "detail": "drain_replan_blocked"}

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "plan_bounce", _fake_plan)
    monkeypatch.setattr(la, "_attempt_drain_bounce", _fake_drain)
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )

    assert len(sent) == 1
    assert sent[0][0] == "nr1"
    digest = sent[0][1]
    assert "7 blockierte Alt-Panes" in digest
    assert "w9:p9" in digest
    for idx in range(1, 7):
        assert f"w1:p{idx}" in digest

    # Erneuter Lauf in derselben Epoche -> 0 weitere Briefe
    sent.clear()
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert sent == []


def test_flush_pending_handovers_coalesces_multiple_killing_timeouts_per_epoch(world, monkeypatch):
    now = time.time()
    state = la._empty_blocked_stale_state()
    for idx, epoch in [(1, 1000.0), (2, 1000.0), (3, 1000.0), (4, 2000.0), (5, 2000.0)]:
        state["pending_handover"][f"w{idx}:p1"] = {
            "status": "killing",
            "conversation_id": f"conv-{idx}",
            "old_pid": 1000 + idx,
            "new_pid": None,
            "switch_epoch": epoch,
            "target_slot": "acc2",
            "cwd": world.cwd,
            "stopped_processes": [{"pid": 2000 + idx, "cmd": "uvicorn", "cwd": world.cwd, "age_s": 500.0}],
            "created_at": now - 400.0,
        }
    la._save_blocked_stale_state(state)

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    la._flush_pending_handovers_if_any()
    assert len(sent) == 2
    assert all(t == "nr1" for t, _ in sent)
    assert "3 blockierte Alt-Panes" in sent[0][1]
    assert "2 blockierte Alt-Panes" in sent[1][1]

    sent.clear()
    la._flush_pending_handovers_if_any()
    assert sent == []


def test_escalation_digest_redacts_tokens_and_secrets():
    digest = la._format_blocked_escalation_digest(
        [
            {
                "kind": "blocked",
                "pane_id": "w1:p1",
                "agy_pid": 4242,
                "tab_label": "#1 Bau",
                "severity": "urgent",
                "detected_reason": "quota_reached",
                "blockers": ["active_or_hung_descendant"],
                "active_descendants": [
                    {
                        "pid": 9001,
                        "cmd": (
                            "uvicorn app --token=secret123 --api-key=mykey999 "
                            "Bearer eyJhbGciOiJIUzI1NiJ9.payload123456.sig123456789 "
                            "sk-proj1234567890abcdef ya29.a0AfH6SMBxSecretToken"
                        ),
                        "cwd": "/srv/app",
                        "age_s": 300.0,
                    }
                ],
                "extra_detail": None,
            }
        ],
        switch_epoch=12345.0,
    )
    assert "uvicorn app" in digest
    assert "secret123" not in digest
    assert "mykey999" not in digest
    assert "eyJhbGciOiJIUzI1NiJ9" not in digest
    assert "sk-proj1234567890abcdef" not in digest
    assert "ya29.a0AfH6SMBxSecretToken" not in digest
    assert "<redacted>" in digest


def test_redact_escalation_text_bounds_long_input_and_redacts_prefix_token():
    redacted_long = la._redact_escalation_text("eyJ-" * 1000)
    assert len(redacted_long) <= la._ESCALATION_REDACT_MAX_CHARS + 1
    assert redacted_long.endswith("…")

    with_token = la._redact_escalation_text("cmd sk-proj1234567890abcdef " + ("eyJ-" * 1000))
    assert len(with_token) <= la._ESCALATION_REDACT_MAX_CHARS + 1
    assert "sk-proj1234567890abcdef" not in with_token
    assert "<redacted>" in with_token


def test_regular_working_panes_defer_then_coalesce_once_after_threshold(world, monkeypatch):
    labels: dict[str, str] = {}
    screens: dict[str, str] = {}
    for idx in range(1, 6):
        pid = f"w1:p{idx}"
        add_agy(world.proc, 4300 + idx, pid, conv=None, start_epoch=BTIME + 10 + idx, cwd=world.cwd)
        labels[f"t-{pid}"] = f"#{idx} Work"
        screens[pid] = "> \n? for shortcuts\n"
    herdr = _BatchHerdr(labels, screens, statuses={pid: "working" for pid in screens})
    monkeypatch.setattr(
        la,
        "plan_bounce",
        lambda _a, pid, _h, **_kw: {
            "pane_id": pid,
            "pid": 4300,
            "tab_label": labels[f"t-{pid}"],
            "recommended_action": "herdr-mutter-kind",
            "blockers": [],
            "live_blockers": ["Pane nicht bereit (agent_status 'working')"],
            "active_descendants": [],
            "pane_status": "working",
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        },
    )
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    now_val = 2000000.0
    monkeypatch.setattr(la.time, "time", lambda: now_val)

    # t=0: reguläre working-Panes eskalieren noch nicht
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert sent == []
    assert la._is_epoch_escalated(la._load_blocked_stale_state(), SWITCH_EPOCH) is False

    # t=+3605s: Schwelle überschritten -> exakt 1 gebündelter Brief mit allen 5 Panes
    now_val += 3605.0
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert len(sent) == 1
    assert "5 blockierte Alt-Panes" in sent[0][1]
    for idx in range(1, 6):
        assert f"w1:p{idx}" in sent[0][1]

    # t=+3665s: derselbe Epochenlauf -> 0 weitere Briefe
    now_val += 60.0
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert len(sent) == 1
