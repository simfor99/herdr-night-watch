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
from test_llm_account import env, write_account  # noqa: E402,F401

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

    # Zweiter Aufruf in derselben Epoche: Die zehn gemeldeten Panes bleiben stumm, eine neu blockierte
    # urgent-Pane wird als eigener Sammelbericht mit nur dieser Pane gemeldet.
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
    assert len(sent) == 1
    digest2 = sent[0][1]
    assert "1 blockierte Alt-Pane" in digest2
    assert "w1:p11" in digest2
    assert "(w1:p1," not in digest2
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
    assert "opaqueValue" not in la._redact_escalation_text("tool --auth Bearer opaqueValue")


def test_redact_escalation_text_bounds_long_input_and_redacts_prefix_token():
    redacted_long = la._redact_escalation_text("eyJ-" * 1000)
    assert len(redacted_long) <= la._ESCALATION_REDACT_MAX_CHARS + 1
    assert redacted_long.endswith("…")

    with_token = la._redact_escalation_text("cmd sk-proj1234567890abcdef " + ("eyJ-" * 1000))
    assert len(with_token) <= la._ESCALATION_REDACT_MAX_CHARS + 1
    assert "sk-proj1234567890abcdef" not in with_token
    assert "<redacted>" in with_token


def test_redact_escalation_text_redacts_token_spanning_2048_boundary():
    token_head = "".join(("sk-", "secret", "Prefix", "123"))  # exakt 18 Zeichen: sk- + 15 Zeichen vor Grenze 2048
    token_tail = "".join(("secret", "Suffix", "4567"))
    prefix = "cmd " + ("a" * (la._ESCALATION_REDACT_MAX_CHARS - 5 - len(token_head))) + " "
    assert len(prefix + token_head) == la._ESCALATION_REDACT_MAX_CHARS

    redacted = la._redact_escalation_text(prefix + token_head + token_tail)
    assert "sk-" not in redacted
    assert "secretPrefix123" not in redacted
    assert "secretSuffix4567" not in redacted
    assert "<redacted>" in redacted


def test_redact_escalation_text_redacts_long_google_id_jwt():
    header = "eyJhbGciOiJSUzI1NiIsImtpZCI6ImFiYzEyMyJ9"
    payload = "eyJ" + ("P" * 797)
    sig = "S" * 128
    jwt = f"{header}.{payload}.{sig}"

    redacted = la._redact_escalation_text(f"id_token {jwt} end")
    assert header not in redacted
    assert payload not in redacted
    assert sig not in redacted
    assert redacted == "id_token <redacted> end"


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

    board: list[list[str]] = []
    monkeypatch.setattr(
        la, "_report_system_board",
        lambda st: board.append(sorted(p for p, e in st.get("blocked", {}).items() if e.get("escalated_at"))) or True,
    )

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
    assert sent == []
    assert board[-1] == [f"w1:p{idx}" for idx in range(1, 6)]

    # t=+3665s: derselbe Epochenlauf -> weiter kein Brief, Tafelzeile bleibt
    now_val += 60.0
    la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False,
        max_bounces=2, quiet_recheck=0.0, herdr=herdr,
    )
    assert sent == []
    assert len(board[-1]) == 5


def _stale_blocked_item(world, pane_id: str = "w1:p1", pid: int = 4101, severity: str = "stale") -> dict:
    return {
        "kind": "blocked",
        "pane_id": pane_id,
        "agy_pid": pid,
        "tab_label": "#1 Bau",
        "severity": severity,
        "detected_reason": "switch_epoch" if severity == "stale" else "quota_reached",
        "blockers": ["composer_draft"],
        "active_descendants": [],
        "extra_detail": None,
        "cwd": world.cwd,
    }


def test_drain_failure_after_harmless_stale_digest_in_same_epoch_is_reported(world, monkeypatch):
    """Regression S1 (Abnahme 1/2): Ein Drain-Fehler nach einer harmlosen stale-Meldung derselben Epoche geht nicht verloren.

    Identische Wiederholungen bleiben dedupliziert; eine später urgent blockierte Pane derselben Epoche wird gemeldet.
    """
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))
    state = la._empty_blocked_stale_state()

    # 1. Harmlose stale-Meldung in der Epoche
    la._flush_blocked_escalation_digest(state, [_stale_blocked_item(world)], switch_epoch=SWITCH_EPOCH)
    assert sent == []

    # 2. Drain-Fehler derselben Pane in derselben Epoche: muss gemeldet werden
    drain_args = dict(
        blocked_state=state,
        switch_epoch=SWITCH_EPOCH,
    )
    descendants = [{"pid": 2001, "cmd": "uvicorn app", "cwd": world.cwd, "age_s": 400.0}]
    la._escalate_drain_failure_to_nr1("w1:p1", "#1 Bau", descendants, "descendants_survived_sigkill", world.cwd, **drain_args)
    assert len(sent) == 1
    assert "[drain_failed/descendants_survived_sigkill]" in sent[0][1]
    assert "uvicorn app" in sent[0][1]

    # 3. Identischer Drain-Fehler erneut -> dedupliziert, kein weiterer Brief
    la._escalate_drain_failure_to_nr1("w1:p1", "#1 Bau", descendants, "descendants_survived_sigkill", world.cwd, **drain_args)
    assert len(sent) == 1

    # 4. Dieselbe Pane wird später urgent (quota) blockiert: neuer Eintrag, wird gemeldet
    la._flush_blocked_escalation_digest(state, [_stale_blocked_item(world, severity="urgent")], switch_epoch=SWITCH_EPOCH)
    assert len(sent) == 2
    assert "[urgent/quota_reached]" in sent[1][1]

    # 5. Identische urgent-Meldung nochmal -> still
    la._flush_blocked_escalation_digest(state, [_stale_blocked_item(world, severity="urgent")], switch_epoch=SWITCH_EPOCH)
    assert len(sent) == 2


def test_failed_drain_failure_digest_is_retried_on_next_run_and_marked_only_after_success(world, monkeypatch):
    """Regression S1 (Abnahme 1/2): Scheitert der Versand (z. B. Exit 77), wird er beim nächsten Lauf erneut versucht.

    Gemeldet wird erst nach erfolgreichem Versand; der dritte Lauf sendet nichts mehr.
    """
    attempts: list[bool] = []

    def _flaky(_target, _msg, **_kw):
        ok = len(attempts) >= 1  # erster Versuch scheitert, alle weiteren gelingen
        attempts.append(ok)
        return (True, "sent") if ok else (False, "send_failed: exit 77")

    monkeypatch.setattr(la, "_send_herdr_message", _flaky)

    state = la._empty_blocked_stale_state()
    state["pending_handover"]["w1:p7"] = {
        "status": "killing",
        "conversation_id": "conv-7",
        "old_pid": 7000,
        "new_pid": None,
        "switch_epoch": SWITCH_EPOCH,
        "target_slot": "acc2",
        "cwd": world.cwd,
        "stopped_processes": [{"pid": 7001, "cmd": "uvicorn", "cwd": world.cwd, "age_s": 500.0}],
        "created_at": time.time() - 400.0,
    }
    la._save_blocked_stale_state(state)

    # Lauf 1: Versand scheitert -> Eintrag bleibt offen, Epoche gilt nicht als gemeldet
    la._flush_pending_handovers_if_any()
    assert attempts == [False]
    after1 = la._load_blocked_stale_state()
    assert after1["pending_handover"]["w1:p7"]["status"] == "bounce_failed"
    assert len(after1["nr1_outbox"]) == 1
    assert la._is_epoch_escalated(after1, SWITCH_EPOCH) is False

    # Lauf 2: derselbe Eintrag wird erneut versucht und gilt erst nach Erfolg als gemeldet
    la._flush_pending_handovers_if_any()
    assert attempts == [False, True]
    after2 = la._load_blocked_stale_state()
    assert after2["nr1_outbox"] == []
    assert la._is_epoch_escalated(after2, SWITCH_EPOCH) is True

    # Lauf 3: nichts Neues, nichts Offenes -> kein Versand mehr
    la._flush_pending_handovers_if_any()
    assert attempts == [False, True]


def test_truncated_digest_keeps_omitted_items_in_outbox_and_delivers_next_run(world, monkeypatch):
    """R1-04: Bei Digest-Kürzung (_ESCALATION_DIGEST_MAX_BYTES) bleiben ausgelassene Einträge in nr1_outbox/unreported."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    long_blockers = [f"blk-{i}-" + ("x" * 1900) for i in range(8)]
    items = []
    state = la._empty_blocked_stale_state()
    for idx in range(1, 6):
        pid = f"w1:p{idx}"
        item = _stale_blocked_item(world, pane_id=pid, pid=4100 + idx, severity="urgent")
        item["blockers"] = list(long_blockers)
        items.append(item)
        state["blocked"][pid] = {
            "pane_id": pid,
            "agy_pid": 4100 + idx,
            "switch_epoch": SWITCH_EPOCH,
            "escalated_at": None,
            "severity": "urgent",
        }
    # Einer der späteren Einträge war bereits in nr1_outbox -> darf durch den gekürzten Versand nicht gelöscht werden.
    la._nr1_outbox_enqueue(state, [items[4]], switch_epoch=SWITCH_EPOCH, now=time.time())

    sent_ok, dirty = la._flush_blocked_escalation_digest(state, items, switch_epoch=SWITCH_EPOCH)
    assert sent_ok is True
    assert dirty is True
    la._save_blocked_stale_state(state)

    assert len(sent) == 1
    digest1 = sent[0][1]
    assert "(+2 weitere" in digest1
    assert "(w1:p1," in digest1
    assert "(w1:p3," in digest1
    assert "(w1:p4," not in digest1
    assert "(w1:p5," not in digest1

    after1 = la._load_blocked_stale_state()
    ek = la._escalation_epoch_key(SWITCH_EPOCH)
    reported1 = set(after1["escalated_epochs"][ek]["reported_keys"])
    assert reported1 == {la._escalation_item_key(it) for it in items[:3]}
    assert after1["blocked"]["w1:p1"]["escalated_at"] is not None
    assert after1["blocked"]["w1:p4"]["escalated_at"] is None
    assert after1["blocked"]["w1:p5"]["escalated_at"] is None
    outbox_panes = [e["item"]["pane_id"] for e in after1["nr1_outbox"]]
    assert outbox_panes == ["w1:p5", "w1:p4"] or set(outbox_panes) == {"w1:p4", "w1:p5"}

    # Nächster Lauf liefert die ausgelassenen Einträge aus nr1_outbox nach.
    la._flush_pending_handovers_if_any()
    assert len(sent) == 2
    digest2 = sent[1][1]
    assert "(w1:p4," in digest2
    assert "(w1:p5," in digest2
    assert "(w1:p1," not in digest2

    after2 = la._load_blocked_stale_state()
    assert after2["nr1_outbox"] == []
    reported2 = set(after2["escalated_epochs"][ek]["reported_keys"])
    assert reported2 == {la._escalation_item_key(it) for it in items}

    # Dritter Lauf: alles zugestellt, nichts weiter zu senden.
    la._flush_pending_handovers_if_any()
    assert len(sent) == 2


def test_flush_pending_handovers_persists_deferred_drain_failure_before_crash(world, monkeypatch):
    """R1-05 (Handover-Timeout): Bei defer_epoch == item_epoch landet der Alarm mit bounce_failed in nr1_outbox."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    state = la._empty_blocked_stale_state()
    state["pending_handover"]["w1:p8"] = {
        "status": "killing",
        "conversation_id": "conv-8",
        "old_pid": 8000,
        "new_pid": None,
        "switch_epoch": SWITCH_EPOCH,
        "target_slot": "acc2",
        "cwd": world.cwd,
        "stopped_processes": [{"pid": 8001, "cmd": "uvicorn", "cwd": world.cwd, "age_s": 500.0}],
        "created_at": time.time() - 400.0,
    }
    la._save_blocked_stale_state(state)

    # Lauf 1: Sammelversand bricht nach _flush_pending_handovers_if_any ab (deferred wird nie versandt).
    deferred: list[dict] = []
    la._flush_pending_handovers_if_any(defer_epoch=SWITCH_EPOCH, deferred_escalations=deferred)
    assert len(deferred) == 1
    assert sent == []

    after_crash = la._load_blocked_stale_state()
    assert after_crash["pending_handover"]["w1:p8"]["status"] == "bounce_failed"
    assert len(after_crash["nr1_outbox"]) == 1
    assert after_crash["nr1_outbox"][0]["item"]["kind"] == "drain_failure"
    assert after_crash["nr1_outbox"][0]["item"]["reason"] == "aborted_during_kill"

    # Lauf 2: nächster Lauf findet den Alarm in nr1_outbox und stellt ihn zu.
    la._flush_pending_handovers_if_any()
    assert len(sent) == 1
    assert "w1:p8" in sent[0][1]
    assert "aborted_during_kill" in sent[0][1]

    after_recover = la._load_blocked_stale_state()
    assert after_recover["nr1_outbox"] == []
    assert la._is_epoch_escalated(after_recover, SWITCH_EPOCH) is True

    # Lauf 3: keine Doppelmeldung.
    la._flush_pending_handovers_if_any()
    assert len(sent) == 1


def test_attempt_drain_bounce_persists_failure_alarm_in_outbox_before_crash(world, monkeypatch):
    """R1-05 (_attempt_drain_bounce): Nach bounce_failed + Prozessabbruch vor Sammelversand bleibt Alarm erhalten."""
    import os

    pid = "w1:p1"
    add_agy(world.proc, 4501, pid, conv=None, start_epoch=BTIME + 10, cwd=world.cwd)
    write_account(world.env.live, "acc2@example.com")
    (world.env.state / "accounts.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "agy": {
                "active_account": "acc2",
                "switch_epoch": SWITCH_EPOCH,
                "slots": [{"id": "acc2", "label": "acc2", "email": "acc2@example.com", "state": "active"}],
            }
        },
    }), encoding="utf-8")
    (world.env.state / "quotas.json").write_text(json.dumps({
        "updated_epoch": time.time(),
        "providers": {
            "agy": {
                "active_account": "acc2",
                "switch_epoch": SWITCH_EPOCH,
                "accounts": [
                    {
                        "id": "acc2",
                        "state": "active",
                        "auth_state": "ok",
                        "lanes": {"gemini": {"weekly_pct": 80, "five_hour_pct": 90}},
                    }
                ],
            }
        },
    }), encoding="utf-8")
    fd_dir = world.proc / "5501" / "fd"
    fd_dir.mkdir(parents=True)
    os.symlink("socket:[77001]", fd_dir / "3")
    net_dir = world.proc / "net"
    net_dir.mkdir(parents=True, exist_ok=True)
    (net_dir / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 0100007F:1F40 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 77001 1 0 0 0 0 0\n",
        encoding="utf-8",
    )
    drain_screen = "─" * 40 + "\n>\n" + "─" * 40 + "\nIndividual quota reached. Please upgrade.\n? for shortcuts\n"
    herdr = _BatchHerdr({f"t-{pid}": "#1 Drain"}, {pid: drain_screen})
    descendant = {
        "pid": 5501,
        "name": "uvicorn",
        "cmd": "uvicorn app:app",
        "argv": ["uvicorn", "app:app"],
        "start_ticks": 100,
        "cpu_s": 0.1,
        "cwd": world.cwd,
        "age_s": 300.0,
    }

    monkeypatch.setattr(
        la,
        "plan_bounce",
        lambda *_a, **_kw: {
            "pane_id": pid,
            "pid": 4501,
            "conversation_id": "conv-1",
            "tab_label": "#1 Drain",
            "recommended_action": "herdr-mutter-kind",
            "blockers": ["active_or_hung_descendant"],
            "live_blockers": [],
            "active_descendants": [descendant],
            "pane_status": "idle",
            "composer_draft": False,
            "statusline_active_turn": False,
            "cwd": world.cwd,
            "role_profile": "bauer",
            "large_db_warning": False,
        },
    )
    monkeypatch.setattr(la, "_check_descendants_quiescent", lambda *_a, **_kw: (True, "ok"))
    monkeypatch.setattr(la, "_is_old_account_dead", lambda *_a, **_kw: True)
    monkeypatch.setattr(la, "_terminate_descendants_safely", lambda *_a, **_kw: (False, [descendant]))

    orig_flush = la._flush_blocked_escalation_digest

    def _crash_before_digest(*_a, **_kw):
        raise SystemExit("simulated crash before digest flush")

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_flush_blocked_escalation_digest", _crash_before_digest)
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    with pytest.raises(SystemExit, match="simulated crash"):
        la._run_autoswitch_phase3_bounces(
            AD,
            current_switch_epoch=SWITCH_EPOCH,
            dry_run=False,
            no_bounce=False,
            max_bounces=2,
            quiet_recheck=0.0,
            herdr=herdr,
        )

    assert sent == []
    after_crash = la._load_blocked_stale_state()
    assert after_crash["pending_handover"][pid]["status"] == "bounce_failed"
    assert len(after_crash["nr1_outbox"]) == 1
    assert after_crash["nr1_outbox"][0]["item"]["kind"] == "drain_failure"
    assert after_crash["nr1_outbox"][0]["item"]["reason"] == "descendants_survived_sigkill"

    # Nächster Lauf (nach Neustart): stellt den Alarm aus nr1_outbox zu.
    monkeypatch.setattr(la, "_flush_blocked_escalation_digest", orig_flush)
    la._flush_pending_handovers_if_any()
    assert len(sent) == 1
    assert pid in sent[0][1]
    assert "descendants_survived_sigkill" in sent[0][1]

    after_recover = la._load_blocked_stale_state()
    assert after_recover["nr1_outbox"] == []
    assert la._is_epoch_escalated(after_recover, SWITCH_EPOCH) is True

    # Keine Doppelmeldung im nächsten Lauf.
    la._flush_pending_handovers_if_any()
    assert len(sent) == 1


def test_overlapping_phase3_runs_with_nr1_outbox_and_no_stale_panes_send_once_without_losing_state(world, monkeypatch):
    """Befund 1: Überlappende Läufe bei nr1_outbox-Retry und find_stale_panes=[] dürfen nur 1x senden."""
    import threading

    pre_state = la._empty_blocked_stale_state()
    item = _stale_blocked_item(world, pane_id="w1:p1", pid=4101, severity="urgent")
    la._nr1_outbox_enqueue(pre_state, [item], switch_epoch=SWITCH_EPOCH, now=time.time())
    pre_state["pending_handover"]["w9:p9"] = {
        "status": "bounce_failed",
        "conversation_id": "conv-9",
        "old_pid": 9900,
        "new_pid": None,
        "switch_epoch": SWITCH_EPOCH,
        "target_slot": "acc2",
        "cwd": world.cwd,
        "stopped_processes": [],
        "created_at": time.time() - 60.0,
    }
    la._save_blocked_stale_state(pre_state)

    herdr = _BatchHerdr({}, {})
    sent: list[tuple[str, str]] = []
    send_lock = threading.Lock()
    in_send_a = threading.Event()
    release_a = threading.Event()
    first_call = True

    def _blocking_send(target, msg, **_kw):
        nonlocal first_call
        is_first = False
        with send_lock:
            sent.append((target, msg))
            if first_call:
                first_call = False
                is_first = True
        if is_first:
            in_send_a.set()
            assert release_a.wait(timeout=5.0)
        return True, "sent"

    monkeypatch.setattr(la, "_send_herdr_message", _blocking_send)

    results: dict[str, tuple[list, dict]] = {}
    errors: list[BaseException] = []

    def _run_a():
        try:
            results["a"] = la._run_autoswitch_phase3_bounces(
                AD,
                current_switch_epoch=SWITCH_EPOCH,
                dry_run=False,
                no_bounce=False,
                max_bounces=2,
                quiet_recheck=0.0,
                herdr=herdr,
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread_a = threading.Thread(target=_run_a, daemon=True)
    thread_a.start()
    assert in_send_a.wait(timeout=5.0)

    try:
        # Lauf B startet, während Lauf A im Sendestub angehalten ist.
        results["b"] = la._run_autoswitch_phase3_bounces(
            AD,
            current_switch_epoch=SWITCH_EPOCH,
            dry_run=False,
            no_bounce=False,
            max_bounces=2,
            quiet_recheck=0.0,
            herdr=herdr,
        )
    finally:
        release_a.set()
        thread_a.join(timeout=5.0)

    assert not errors
    assert len(sent) == 1
    after = la._load_blocked_stale_state()
    assert after["nr1_outbox"] == []
    assert la._is_epoch_escalated(after, SWITCH_EPOCH) is True
    assert "w9:p9" in after["pending_handover"]


def test_flush_and_save_pending_escalations_fails_closed_when_bounce_lock_busy(world, monkeypatch):
    """Befund 1 (fail-closed): Ist der Bounce-Lock belegt, bleibt der nr1_outbox-Eintrag sauber stehen."""
    import fcntl
    import os

    pre_state = la._empty_blocked_stale_state()
    item = _stale_blocked_item(world, pane_id="w1:p1", pid=4101)
    la._nr1_outbox_enqueue(pre_state, [item], switch_epoch=SWITCH_EPOCH, now=time.time())
    la._save_blocked_stale_state(pre_state)

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    root = la.ensure_state()
    lock_fd = os.open(root / la.AUTO_SWITCH_BOUNCE_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        la._flush_and_save_pending_escalations([item], switch_epoch=SWITCH_EPOCH)
    finally:
        os.close(lock_fd)

    assert sent == []
    after = la._load_blocked_stale_state()
    assert len(after["nr1_outbox"]) == 1
    assert la._is_epoch_escalated(after, SWITCH_EPOCH) is False


def test_old_epoch_retry_does_not_suppress_new_working_pane_escalation(world, monkeypatch):
    """Befund 2 (a): Alter Retry (Epoche 123, PID 99) darf neue working-Pane (Epoche 124, PID 100) nicht unterdrücken."""
    old_epoch = SWITCH_EPOCH - 100.0
    new_epoch = SWITCH_EPOCH

    pid = "w1:p1"
    add_agy(world.proc, 100, pid, conv=None, start_epoch=BTIME + 10, cwd=world.cwd)
    herdr = _BatchHerdr({f"t-{pid}": "#1 Work"}, {pid: "> \n? for shortcuts\n"}, statuses={pid: "working"})
    monkeypatch.setattr(
        la,
        "plan_bounce",
        lambda _a, p_id, _h, **_kw: {
            "pane_id": p_id,
            "pid": 100,
            "tab_label": "#1 Work",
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

    now_val = 2000000.0
    monkeypatch.setattr(la.time, "time", lambda: now_val)

    # Alter unzugestellter Retry aus Epoche 123 mit alter PID 99 in nr1_outbox
    pre_state = la._empty_blocked_stale_state()
    old_item = _stale_blocked_item(world, pane_id=pid, pid=99, severity="urgent")
    la._nr1_outbox_enqueue(pre_state, [old_item], switch_epoch=old_epoch, now=now_val - 500.0)
    la._save_blocked_stale_state(pre_state)

    sent: list[tuple[str, str]] = []
    send_should_succeed = False

    def _flaky_send(target, msg, **_kw):
        if not send_should_succeed:
            return False, "send_failed: transient"
        sent.append((target, msg))
        return True, "sent"

    monkeypatch.setattr(la, "_send_herdr_message", _flaky_send)

    # t=0 in neuer Epoche: alter Retry scheitert noch, neue working-Pane (PID 100) wird in blocked erfasst.
    la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=new_epoch,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )
    assert sent == []

    # t=+3605s: alter Retry gelingt, direkt danach überschreitet die neue working-Pane die 60-Min-Schwelle.
    now_val += 3605.0
    send_should_succeed = True
    la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=new_epoch,
        dry_run=False,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )

    assert len(sent) == 1
    assert f"Epoche {int(old_epoch)}" in sent[0][1]
    assert "PID 99" in sent[0][1]
    entry = la._load_blocked_stale_state()["blocked"][pid]
    assert entry["agy_pid"] == 100
    assert entry["escalated_at"] == now_val


def test_stale_retry_flush_does_not_suppress_severity_change_to_urgent_on_same_pane(world, monkeypatch):
    """Befund 2 (b): Schwerewechsel (stale -> urgent) auf derselben Pane darf nicht durch stale-Flush unterdrückt werden."""
    pid = "w1:p1"
    now_val = 2000000.0
    monkeypatch.setattr(la.time, "time", lambda: now_val)

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, msg, **_kw: sent.append((t, msg)) or (True, "sent"))

    state = la._empty_blocked_stale_state()
    # Pane ist bereits als urgent (quota_reached) erfasst, aber noch nicht eskaliert.
    la._record_and_maybe_escalate_blocked_pane(
        state,
        pane_id=pid,
        agy_pid=100,
        switch_epoch=SWITCH_EPOCH,
        tab_label="#1 Bau",
        role_profile="bauer",
        detected_reason="quota_reached",
        blockers=["composer_draft"],
        active_descendants=[],
        cwd=world.cwd,
        pane_status="idle",
        pending_escalations=[],
    )
    assert state["blocked"][pid]["escalated_at"] is None

    # Ein älterer stale-Eintrag derselben Pane/Epoche/PID wird erfolgreich geflusht (z. B. aus Outbox/Retry).
    stale_item = _stale_blocked_item(world, pane_id=pid, pid=100, severity="stale")
    la._flush_blocked_escalation_digest(state, [stale_item], switch_epoch=SWITCH_EPOCH)
    assert sent == []
    # Der urgent-Eintrag in blocked darf dadurch NICHT als eskaliert markiert sein.
    assert state["blocked"][pid]["escalated_at"] is None

    # Jetzt wird die urgent-Eskalation ausgewertet -> darf nicht unterdrückt werden.
    pending_urgent: list[dict] = []
    la._record_and_maybe_escalate_blocked_pane(
        state,
        pane_id=pid,
        agy_pid=100,
        switch_epoch=SWITCH_EPOCH,
        tab_label="#1 Bau",
        role_profile="bauer",
        detected_reason="quota_reached",
        blockers=["composer_draft"],
        active_descendants=[],
        cwd=world.cwd,
        pane_status="idle",
        pending_escalations=pending_urgent,
    )
    assert len(pending_urgent) == 1
    la._flush_blocked_escalation_digest(state, pending_urgent, switch_epoch=SWITCH_EPOCH)
    assert len(sent) == 1
    assert "[urgent/quota_reached]" in sent[0][1]
    assert state["blocked"][pid]["escalated_at"] == now_val
