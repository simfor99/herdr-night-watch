"""Tests für den Auto-Switch-Schwellwert-Deadlock (P0-Fix).

Prüft zwei Invarianten hermetisch:
1. Sub-Lane-Switch-Trigger: Ist eine Sub-Lane (z. B. `claude_gpt_weekly == 0 %`) auf dem aktiven
   Konto erschöpft, während ein gesundes Reservekonto (`acc3`) sowohl Primary- als auch Sub-Lane
   bedient, schaltet `auto-switch` um — ohne FEFO-Ping-Pong zurück auf den kaputten Slot.
2. Schwellwert-Invariante (`switch_threshold >= dispatcher_reserve_floor`): Übersteigt der im
   Model-Catalog gesetzte Dispatcher-Reserve-Floor der Primary-Lane `DRAIN_ZERO_THRESHOLD_PCT`,
   schaltet `auto-switch` spätestens an diesem Floor um statt im `stay_healthy`-Deadlock zu kleben.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import llm_account as la  # noqa: E402
from test_auto_switch import (  # noqa: E402
    RESET_5H,
    RESET_EARLIER,
    RESET_LATER,
    _read_registry_block,
    _setup_two_slots,
    _write_quotas,
)
from test_llm_account import env as account_env  # noqa: E402
from test_llm_account import set_usage, tsv, write_account  # noqa: E402

env = account_env


def _write_catalog(tmp_path: Path, *, gemini_floor: int = 0, claude_gpt_floor: int = 15) -> Path:
    cat = {
        "profiles": {
            "dispatcher": {
                "floors": {
                    "agy": {"scope": "gemini", "min_percent": gemini_floor},
                    "agy_claude": {"scope": "claude_gpt", "min_percent": claude_gpt_floor},
                }
            }
        }
    }
    p = tmp_path / "model-catalog.json"
    p.write_text(json.dumps(cat, indent=2), encoding="utf-8")
    return p


def _acc_split(
    slot_id: str,
    *,
    gemini_w: int,
    gemini_5h: int | None,
    claude_w: int,
    claude_5h: int | None,
    weekly_reset: str,
    is_active: bool = False,
) -> dict:
    return {
        "id": slot_id,
        "label": slot_id,
        "email": f"{slot_id}@example.test",
        "state": la.ACTIVE,
        "is_active": is_active,
        "auth_state": la.AUTH_OK,
        "lanes": {
            "gemini": {
                "five_hour_pct": gemini_5h,
                "five_hour_reset": RESET_5H,
                "weekly_pct": gemini_w,
                "weekly_reset": weekly_reset,
            },
            "claude_gpt": {
                "five_hour_pct": claude_5h,
                "five_hour_reset": RESET_5H if claude_5h is not None else None,
                "weekly_pct": claude_w,
                "weekly_reset": weekly_reset,
            },
        },
    }


def test_sub_lane_claude_gpt_exhausted_switches_to_healthy_reserve_no_ping_pong(env, monkeypatch, tmp_path):
    """Live-Szenario 16:29 CET: acc2 (6% gemini / 0% claude_gpt, five_hour=None) -> switch auf acc3 (97%/82%), kein FEFO-Rücksprung."""
    cat = _write_catalog(tmp_path, gemini_floor=0, claude_gpt_floor=15)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))
    _setup_two_slots(env, active="acc2", switch_epoch=time.time() - 600)
    write_account(env.live, "c@example.test")
    assert la.main(["save", "agy", "acc3", "--label", "Acc3"]) == 0
    assert la.main(["use", "agy", "acc2"]) == 0
    reg_path = env.state / "accounts.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["providers"]["agy"]["switch_epoch"] = time.time() - 600
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")

    # Live-Usage: acc1 tot, acc2 gemini=6% / claude_gpt=0% (5h fehlt), acc3 gesund (97% / 82%)
    set_usage(env, {
        "a@example.test": tsv(100, 0, None, 0, resetw=RESET_EARLIER),
        "b@example.test": tsv(89, 6, None, 0, resetw=RESET_EARLIER),
        "c@example.test": tsv(100, 97, 100, 82, resetw=RESET_LATER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert out["decision"] == "switched"
    assert out["previous_account"] == "acc2"
    assert out["target_slot"] == "acc3"
    assert out["active_account"] == "acc3"
    assert out["trigger_reason"] == "sub_lane_claude_gpt_exhausted"
    assert _read_registry_block(env)["active_account"] == "acc3"

    # Nächster Tick nach Cooldown: darf NICHT per FEFO auf acc2 zurückspringen, solange claude_gpt=0%!
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["providers"]["agy"]["switch_epoch"] = time.time() - 600
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
    out_next = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert out_next["decision"] == "stay_healthy"
    assert out_next["active_account"] == "acc3"

    # Sobald acc2 auf claude_gpt resettet (100 %), greift der FEFO-Rückwechsel wieder regulär.
    set_usage(env, {
        "a@example.test": tsv(100, 0, None, 0, resetw=RESET_EARLIER),
        "b@example.test": tsv(89, 50, 100, 100, resetw=RESET_EARLIER),
        "c@example.test": tsv(100, 97, 100, 82, resetw=RESET_LATER),
    })
    out_fefo = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert out_fefo["decision"] == "switched"
    assert out_fefo["active_account"] == "acc2"
    assert out_fefo["trigger_reason"] == "fefo_earlier_reset_ready"


def test_sub_lane_exhausted_without_healthy_backup_stays_on_usable_primary():
    """Kein gesundes Reservekonto für claude_gpt -> nicht blind von nutzbarem Gemini (6%) wegwechseln."""
    accounts = [
        _acc_split("acc1", gemini_w=90, gemini_5h=90, claude_w=0, claude_5h=None, weekly_reset=RESET_LATER),
        _acc_split("acc2", gemini_w=6, gemini_5h=89, claude_w=0, claude_5h=None, weekly_reset=RESET_EARLIER, is_active=True),
    ]
    res = la._evaluate_auto_switch_decision(
        accounts,
        "acc2",
        "gemini",
        sibling_lanes=("claude_gpt",),
        dispatcher_floors={"gemini": 0.0, "claude_gpt": 15.0},
    )
    assert res["action"] == "stay_healthy"
    assert res["target_slot"] is None


def test_dispatcher_reserve_floor_invariant_prevents_primary_deadlock(env, monkeypatch, tmp_path):
    """Invariante switch_threshold >= dispatcher_reserve_floor: bei Floor 15 % schaltet 6 % um, kein FEFO-Rücksprung unter Floor."""
    cat = _write_catalog(tmp_path, gemini_floor=15, claude_gpt_floor=15)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))
    _setup_two_slots(env, active="acc2", switch_epoch=time.time() - 600)
    set_usage(env, {
        "a@example.test": tsv(100, 95, 100, 90, resetw=RESET_LATER),
        "b@example.test": tsv(89, 6, 100, 50, resetw=RESET_EARLIER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert out["decision"] == "switched"
    assert out["active_account"] == "acc1"
    assert out["trigger_reason"] == "weekly_reserve_floor"

    # Anti-Ping-Pong: acc2 liegt bei 14 % (<= 15 % Floor) -> kein FEFO-Rückwechsel!
    reg_path = env.state / "accounts.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["providers"]["agy"]["switch_epoch"] = time.time() - 600
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")
    set_usage(env, {
        "a@example.test": tsv(100, 95, 100, 90, resetw=RESET_LATER),
        "b@example.test": tsv(89, 14, 100, 50, resetw=RESET_EARLIER),
    })
    out_stay = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert out_stay["decision"] == "stay_healthy"
    assert out_stay["active_account"] == "acc1"


def test_sub_lane_switch_uses_emergency_cooldown(env, monkeypatch, tmp_path):
    """Sub-Lane-Switch nutzt Emergency-Cooldown (15 s statt 300 s), um Tor-5 sofort zu entsperren."""
    cat = _write_catalog(tmp_path, gemini_floor=0, claude_gpt_floor=15)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))
    _setup_two_slots(env, active="acc2", switch_epoch=time.time() - 30)  # 30s > 15s Emergency, < 300s Standard
    set_usage(env, {
        "a@example.test": tsv(100, 97, 100, 82, resetw=RESET_LATER),
        "b@example.test": tsv(89, 6, None, 0, resetw=RESET_EARLIER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, cooldown=300))
    assert out["decision"] == "switched"
    assert out["active_account"] == "acc1"
    assert out["trigger_reason"] == "sub_lane_claude_gpt_exhausted"


def test_cache_fast_path_detects_sub_lane_exhaustion_without_force_probe(env, monkeypatch, tmp_path):
    """Auch im Cache-Fast-Path löst erschöpftes claude_gpt=0% sofort Live-Verify und Switch aus."""
    cat = _write_catalog(tmp_path, gemini_floor=0, claude_gpt_floor=15)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))
    block = _setup_two_slots(env, active="acc2", switch_epoch=time.time() - 600)
    _write_quotas(
        env,
        active="acc2",
        switch_epoch=block["switch_epoch"],
        updated_epoch=time.time() - 10,
        accounts=[
            _acc_split("acc1", gemini_w=97, gemini_5h=100, claude_w=82, claude_5h=100, weekly_reset=RESET_LATER),
            _acc_split("acc2", gemini_w=6, gemini_5h=89, claude_w=0, claude_5h=None, weekly_reset=RESET_EARLIER, is_active=True),
        ],
    )
    set_usage(env, {
        "a@example.test": tsv(100, 97, 100, 82, resetw=RESET_LATER),
        "b@example.test": tsv(89, 6, None, 0, resetw=RESET_EARLIER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, max_quota_age=90))
    assert out["probe_used"] is True
    assert out["decision"] == "switched"
    assert out["active_account"] == "acc1"
    assert out["trigger_reason"] == "sub_lane_claude_gpt_exhausted"


# ---------------------------------------------------------------------------
# Dispatcher-Reserve aus settings.json (2.45) + E1/E2-Invarianzen
# ---------------------------------------------------------------------------


def _write_settings(
    tmp_path: Path,
    *,
    agy_reserve: object = 15,
    agy_claude_reserve: object | None = None,
    name: str = "settings.json",
) -> Path:
    providers: dict[str, object] = {}
    if agy_reserve is not None:
        providers["agy"] = {"reservePercent": agy_reserve, "quotaProvider": "agy"}
    if agy_claude_reserve is not None:
        providers["agy_claude"] = {"reservePercent": agy_claude_reserve, "quotaProvider": "agy"}
    p = tmp_path / name
    p.write_text(json.dumps({"providers": providers}, indent=2), encoding="utf-8")
    return p


def _configure_catalog_and_settings(
    monkeypatch,
    tmp_path: Path,
    *,
    gemini_floor: int = 0,
    claude_gpt_floor: int = 15,
    agy_reserve: object = 15,
    agy_claude_reserve: object | None = None,
) -> tuple[Path, Path]:
    cat = _write_catalog(tmp_path, gemini_floor=gemini_floor, claude_gpt_floor=claude_gpt_floor)
    settings = _write_settings(tmp_path, agy_reserve=agy_reserve, agy_claude_reserve=agy_claude_reserve)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))
    monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(settings))
    return cat, settings


def _age_switch_epoch(env, age_s: float = 600.0) -> None:
    reg_path = env.state / "accounts.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    reg["providers"]["agy"]["switch_epoch"] = time.time() - age_s
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")


def _set_preferred_account(env, slot_id: str | None) -> None:
    reg_path = env.state / "accounts.json"
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    if slot_id is None:
        reg["providers"]["agy"].pop("preferred_account", None)
    else:
        reg["providers"]["agy"]["preferred_account"] = slot_id
    reg_path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")


def _setup_live_2118_replay(env, monkeypatch, tmp_path: Path, *, active: str = "acc1") -> None:
    """Bildet den 21:18-Stand ab: Katalog gemini=0, settings.json agy=15, acc3 retired."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, claude_gpt_floor=15, agy_reserve=15)
    _setup_two_slots(env, active=active, switch_epoch=time.time() - 600)
    write_account(env.live, "business@example.test")
    assert la.main(["save", "agy", "acc3", "--label", "business"]) == 0
    assert la.main(["use", "agy", active]) == 0
    assert la.main(["retire", "agy", "acc3"]) == 0
    _age_switch_epoch(env, 600.0)


def test_live_2118_replay_15_pct_active_99_pct_reserve_switches(env, monkeypatch, tmp_path):
    """Abnahmefall 21:18: Katalog 0, settings 15, acc1 15%/84% aktiv, acc2 99%/100%, acc3 retired -> Wechsel auf acc2."""
    _setup_live_2118_replay(env, monkeypatch, tmp_path, active="acc1")
    set_usage(env, {
        "a@example.test": tsv(84, 15, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
        "business@example.test": tsv(100, 100, 100, 100, resetw=RESET_EARLIER),
    })

    dry = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, dry_run=True, no_bounce=True))
    assert dry["decision"] == "dry_run_would_switch"
    assert dry["target_slot"] == "acc2"
    assert dry["trigger_reason"] == "weekly_reserve_floor"
    assert _read_registry_block(env)["active_account"] == "acc1"

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert out["decision"] == "switched"
    assert out["previous_account"] == "acc1"
    assert out["target_slot"] == "acc2"
    assert out["active_account"] == "acc2"
    assert out["trigger_reason"] == "weekly_reserve_floor"
    block = _read_registry_block(env)
    assert block["active_account"] == "acc2"
    acc3 = next(s for s in block["slots"] if s["id"] == "acc3")
    assert acc3["state"] == la.RETIRED


@pytest.mark.parametrize(
    ("weekly_pct", "five_hour_pct", "expected_decision", "expected_reason"),
    [
        (17, 84, "switched", "weekly_reserve_floor"),
        (18, 84, "stay_healthy", None),
        (84, 17, "switched", "five_hour_reserve_floor"),
        (84, 18, "stay_healthy", None),
    ],
)
def test_reserve_switch_buffer_2_pct_above_settings_floor(
    env, monkeypatch, tmp_path, weekly_pct, five_hour_pct, expected_decision, expected_reason
):
    """Abstand 2 Prozentpunkte über Reserve 15: Wechsel bei <= 17 %, stay_healthy ab 18 % (Woche und 5 h)."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, agy_reserve=15)
    _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    set_usage(env, {
        "a@example.test": tsv(five_hour_pct, weekly_pct, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert out["decision"] == expected_decision
    assert out["trigger_reason"] == expected_reason


@pytest.mark.parametrize("reserve_weekly", [15, 16, 17])
def test_both_tight_weekly_does_not_switch(env, monkeypatch, tmp_path, reserve_weekly):
    """Beide Konten knapp auf der Wochenachse (aktiv 15 %, Reserve 15..17 %) -> all_slots_exhausted, kein Wechsel."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, agy_reserve=15)
    _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    set_usage(env, {
        "a@example.test": tsv(84, 15, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, reserve_weekly, 100, 99, resetw=RESET_LATER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert out["decision"] == "all_slots_exhausted"
    assert out["active_account"] == "acc1"
    assert _read_registry_block(env)["active_account"] == "acc1"


@pytest.mark.parametrize("reserve_5h", [10, 15, 17])
def test_e1_5h_parity_both_tight_or_mixed_axes_all_slots_exhausted(reserve_5h):
    """E1: _reserve_healthy darf kein Konto mit 10..17 % 5 h wählen, wenn switch_threshold == 17 %."""
    # Beide 80/99 % Woche, beide 15..17 % 5 h -> kein Ping-Pong
    same_axis = [
        _acc_split("acc1", gemini_w=80, gemini_5h=15, claude_w=80, claude_5h=80, weekly_reset=RESET_EARLIER, is_active=True),
        _acc_split("acc2", gemini_w=99, gemini_5h=reserve_5h, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER),
    ]
    res_same = la._evaluate_auto_switch_decision(
        same_axis, "acc1", "gemini", sibling_lanes=("claude_gpt",), dispatcher_floors={"gemini": 15.0, "claude_gpt": 15.0}
    )
    assert res_same["action"] == "all_slots_exhausted"
    assert res_same["target_slot"] is None

    # Gemischte Achsen: aktiv 15 % Woche / 84 % 5 h, Reserve 99 % Woche / 10..17 % 5 h
    mixed = [
        _acc_split("acc1", gemini_w=15, gemini_5h=84, claude_w=80, claude_5h=80, weekly_reset=RESET_EARLIER, is_active=True),
        _acc_split("acc2", gemini_w=99, gemini_5h=reserve_5h, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER),
    ]
    res_mixed = la._evaluate_auto_switch_decision(
        mixed, "acc1", "gemini", sibling_lanes=("claude_gpt",), dispatcher_floors={"gemini": 15.0, "claude_gpt": 15.0}
    )
    assert res_mixed["action"] == "all_slots_exhausted"
    assert res_mixed["target_slot"] is None


def test_e1_tier1_prefers_full_healthy_over_18_pct_5h_tier2_still_allows_18_pct():
    """E1: Reserve A (99 % / 18 % 5 h, früherer Reset) ist nur tier2; tier1 wählt Reserve B (99 % / 80 % 5 h)."""
    active = _acc_split("acc1", gemini_w=15, gemini_5h=84, claude_w=80, claude_5h=80, weekly_reset=RESET_EARLIER, is_active=True)
    res_a = _acc_split("acc2", gemini_w=99, gemini_5h=18, claude_w=99, claude_5h=99, weekly_reset=RESET_EARLIER)
    res_b = _acc_split("acc3", gemini_w=99, gemini_5h=80, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER)
    floors = {"gemini": 15.0, "claude_gpt": 15.0}

    both = la._evaluate_auto_switch_decision([active, res_a, res_b], "acc1", "gemini", dispatcher_floors=floors)
    assert both["action"] == "switch"
    assert both["target_slot"] == "acc3"

    only_a = la._evaluate_auto_switch_decision([active, res_a], "acc1", "gemini", dispatcher_floors=floors)
    assert only_a["action"] == "switch"
    assert only_a["target_slot"] == "acc2"

    # Phase-3-Parität: has_healthy_target_account mit 17.0 bestätigt 18 % als gesund, 17 % als ungesund.
    policy = la._load_daemon_policy()
    assert policy is not None
    now = time.time()
    reg = {
        "active_account": "acc2",
        "switch_epoch": 100.0,
        "slots": [{"id": "acc1", "state": la.ACTIVE}, {"id": "acc2", "state": la.ACTIVE}],
    }
    snap_18 = {
        "updated_epoch": now,
        "providers": {"agy": {"active_account": "acc2", "switch_epoch": 100.0, "accounts": [active, res_a]}},
    }
    ok_18, reason_18 = policy.has_healthy_target_account(
        reg, snap_18, provider_name="agy", primary_lane="gemini", primary_switch_threshold=17.0, now=now
    )
    assert ok_18 is True, reason_18
    res_17 = _acc_split("acc2", gemini_w=99, gemini_5h=17, claude_w=99, claude_5h=99, weekly_reset=RESET_EARLIER)
    snap_17 = {
        "updated_epoch": now,
        "providers": {"agy": {"active_account": "acc2", "switch_epoch": 100.0, "accounts": [active, res_17]}},
    }
    ok_17, reason_17 = policy.has_healthy_target_account(
        reg, snap_17, provider_name="agy", primary_lane="gemini", primary_switch_threshold=17.0, now=now
    )
    assert ok_17 is False
    assert reason_17 == "target_quota_at_or_below_threshold"


def test_e1_path_a2_sub_lane_exhausted_rejects_reserve_with_15_pct_5h():
    """E1 (Pfad A2): claude_gpt=0% darf nicht auf ein Reservekonto mit 99 % Woche / 15 % 5 h (gesperrt) wechseln."""
    accounts = [
        _acc_split("acc1", gemini_w=50, gemini_5h=80, claude_w=0, claude_5h=None, weekly_reset=RESET_EARLIER, is_active=True),
        _acc_split("acc2", gemini_w=99, gemini_5h=15, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER),
    ]
    res = la._evaluate_auto_switch_decision(
        accounts,
        "acc1",
        "gemini",
        sibling_lanes=("claude_gpt",),
        dispatcher_floors={"gemini": 15.0, "claude_gpt": 15.0},
    )
    assert res["action"] == "stay_healthy"
    assert res["target_slot"] is None


@pytest.mark.parametrize("return_weekly", [18, 20, 21])
def test_no_return_before_hysteresis_weekly_with_preferred_and_fefo(env, monkeypatch, tmp_path, return_weekly):
    """Kein Rückwechsel vor 22 % Woche (weder FEFO noch preferred_account); erst ab 22 % / Auffüllung."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, agy_reserve=15)
    _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    _set_preferred_account(env, "acc1")
    set_usage(env, {
        "a@example.test": tsv(84, 15, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    first = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert first["decision"] == "switched"
    assert first["active_account"] == "acc2"

    _age_switch_epoch(env, 600.0)
    set_usage(env, {
        "a@example.test": tsv(84, return_weekly, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    stay = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert stay["decision"] == "stay_healthy"
    assert stay["active_account"] == "acc2"

    set_usage(env, {
        "a@example.test": tsv(84, 22, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    back = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert back["decision"] == "switched"
    assert back["active_account"] == "acc1"
    assert back["trigger_reason"] == "preferred_account"

    # Auch ohne preferred_account: erst ab 22 % FEFO-Rückwechsel, vorher stay_healthy.
    _set_preferred_account(env, None)
    assert la.main(["use", "agy", "acc2"]) == 0
    _age_switch_epoch(env, 600.0)
    set_usage(env, {
        "a@example.test": tsv(84, return_weekly, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    fefo_stay = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert fefo_stay["decision"] == "stay_healthy"

    set_usage(env, {
        "a@example.test": tsv(84, 100, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    fefo_back = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert fefo_back["decision"] == "switched"
    assert fefo_back["active_account"] == "acc1"
    assert fefo_back["trigger_reason"] == "fefo_earlier_reset_ready"


@pytest.mark.parametrize("return_5h", [20, 21])
def test_e2_5h_hysteresis_at_floor_15(return_5h):
    """E2 (Floor 15): 5h-Rückkehrschwelle ist 22 % (volle 5 Punkte über 17 %); 20..21 % wechselt weder FEFO noch preferred zurück."""
    accounts = [
        _acc_split("acc1", gemini_w=80, gemini_5h=return_5h, claude_w=80, claude_5h=80, weekly_reset=RESET_EARLIER),
        _acc_split("acc2", gemini_w=99, gemini_5h=99, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER, is_active=True),
    ]
    floors = {"gemini": 15.0, "claude_gpt": 15.0}
    assert la._evaluate_auto_switch_decision(accounts, "acc2", "gemini", dispatcher_floors=floors)["action"] == "stay_healthy"
    assert (
        la._evaluate_auto_switch_decision(
            accounts, "acc2", "gemini", dispatcher_floors=floors, preferred_slot="acc1"
        )["action"]
        == "stay_healthy"
    )

    ready = [
        _acc_split("acc1", gemini_w=80, gemini_5h=22, claude_w=80, claude_5h=80, weekly_reset=RESET_EARLIER),
        _acc_split("acc2", gemini_w=99, gemini_5h=99, claude_w=99, claude_5h=99, weekly_reset=RESET_LATER, is_active=True),
    ]
    res_fefo = la._evaluate_auto_switch_decision(ready, "acc2", "gemini", dispatcher_floors=floors)
    assert res_fefo["action"] == "switch"
    assert res_fefo["trigger_reason"] == "fefo_earlier_reset_ready"
    res_pref = la._evaluate_auto_switch_decision(ready, "acc2", "gemini", dispatcher_floors=floors, preferred_slot="acc1")
    assert res_pref["action"] == "switch"
    assert res_pref["trigger_reason"] == "preferred_account"


@pytest.mark.parametrize("return_5h", [20, 21, 22, 26])
def test_e2_5h_hysteresis_at_floor_20_no_ping_pong_over_two_ticks(env, monkeypatch, tmp_path, return_5h):
    """E2 (Floor 20 -> switch 22, return 27): nach five_hour_reserve_floor kein Rückwechsel bei 20..26 % 5 h."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=20, agy_reserve=15)
    _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    _set_preferred_account(env, "acc1")
    set_usage(env, {
        "a@example.test": tsv(22, 80, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })

    left = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True))
    assert left["decision"] == "switched"
    assert left["active_account"] == "acc2"
    assert left["trigger_reason"] == "five_hour_reserve_floor"

    # Zwei Ticks in Folge unterhalb von 27 % 5 h: weder preferred noch FEFO dürfen zurückwechseln.
    set_usage(env, {
        "a@example.test": tsv(return_5h, 80, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    for pref in ("acc1", None):
        _set_preferred_account(env, pref)
        _age_switch_epoch(env, 600.0)
        stay = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
        assert stay["decision"] == "stay_healthy"
        assert stay["active_account"] == "acc2"

    # Erst ab 27 % Woche und 27 % 5 h erfolgt der Rückwechsel.
    _set_preferred_account(env, "acc1")
    _age_switch_epoch(env, 600.0)
    set_usage(env, {
        "a@example.test": tsv(27, 27, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })
    back = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, force_probe=True))
    assert back["decision"] == "switched"
    assert back["active_account"] == "acc1"
    assert back["trigger_reason"] == "preferred_account"


def test_higher_value_wins_between_catalog_and_settings(tmp_path):
    """Der höhere Wert zwischen model-catalog.json und settings.json gilt."""
    cat20 = _write_catalog(tmp_path, gemini_floor=20, claude_gpt_floor=10)
    set15 = _write_settings(tmp_path, agy_reserve=15, agy_claude_reserve=15, name="s15.json")
    floors = la._load_dispatcher_lane_floors("agy", ("gemini", "claude_gpt"), catalog_path=cat20, settings_path=set15)
    assert floors == {"gemini": 20.0, "claude_gpt": 15.0}
    assert la._lane_switch_thresholds(floors, "gemini") == (20.0, 22.0, 27.0, 27.0)

    cat0_dir = tmp_path / "cat0"
    cat0_dir.mkdir()
    cat0 = _write_catalog(cat0_dir, gemini_floor=0, claude_gpt_floor=15)
    floors2 = la._load_dispatcher_lane_floors("agy", ("gemini", "claude_gpt"), catalog_path=cat0, settings_path=set15)
    assert floors2 == {"gemini": 15.0, "claude_gpt": 15.0}
    assert la._lane_switch_thresholds(floors2, "gemini") == (15.0, 17.0, 22.0, 22.0)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "corrupt_json",
        "symlink_file",
        "symlink_parent",
        "fifo",
        "env_empty",
        "env_relative",
        "bool_true",
        "nan",
        "string",
        "negative",
        "over_100",
        "no_providers",
    ],
)
def test_unreadable_or_invalid_settings_fall_back_to_catalog(monkeypatch, tmp_path, case):
    """Alle unlesbaren/ungültigen/verlinkten settings.json-Fälle fallen ohne Crash auf den Katalogwert zurück."""
    cat = _write_catalog(tmp_path, gemini_floor=12, claude_gpt_floor=15)
    monkeypatch.setenv("LLM_ACCOUNT_MODEL_CATALOG_FILE", str(cat))

    if case == "missing":
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(tmp_path / "does-not-exist.json"))
    elif case == "corrupt_json":
        p = tmp_path / "settings.json"
        p.write_text("{broken json", encoding="utf-8")
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "symlink_file":
        real = _write_settings(tmp_path, agy_reserve=99, name="real.json")
        link = tmp_path / "link.json"
        os.symlink(real, link)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(link))
    elif case == "symlink_parent":
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        _write_settings(real_dir, agy_reserve=99, name="settings.json")
        link_dir = tmp_path / "link_dir"
        os.symlink(real_dir, link_dir)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(link_dir / "settings.json"))
    elif case == "fifo":
        fifo = tmp_path / "settings.fifo"
        os.mkfifo(fifo)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(fifo))
    elif case == "env_empty":
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", "")
    elif case == "env_relative":
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", "relative/settings.json")
    elif case == "bool_true":
        p = _write_settings(tmp_path, agy_reserve=True)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "nan":
        p = tmp_path / "settings.json"
        p.write_text('{"providers":{"agy":{"reservePercent":NaN}}}', encoding="utf-8")
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "string":
        p = _write_settings(tmp_path, agy_reserve="15")
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "negative":
        p = _write_settings(tmp_path, agy_reserve=-1)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "over_100":
        p = _write_settings(tmp_path, agy_reserve=101)
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))
    elif case == "no_providers":
        p = tmp_path / "settings.json"
        p.write_text('{"other": {}}', encoding="utf-8")
        monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(p))

    floors = la._load_dispatcher_lane_floors("agy", ("gemini", "claude_gpt"))
    assert floors == {"gemini": 12.0, "claude_gpt": 15.0}


def test_phase3_uses_buffered_threshold_17(env, monkeypatch, tmp_path):
    """Phase 3 ruft _lane_switch_thresholds auf und übergibt 17.0 (nicht 15.0) an has_healthy_target_account."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, agy_reserve=15)
    _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    monkeypatch.setattr(la, "find_stale_panes", lambda *_a, **_kw: [{"pane_id": "w1:p1", "pid": 4242, "start_epoch": time.time() - 700}])
    monkeypatch.setattr(la, "disk_token_blockers", lambda *_a, **_kw: [])

    class _FakeHerdr:
        def pane_list(self):
            return []

        def screen_text(self, pane_id):
            return ""

    policy = la._load_daemon_policy()
    assert policy is not None
    seen: list[float] = []
    real_fn = policy.has_healthy_target_account

    def _spy(*args, **kwargs):
        seen.append(float(kwargs["primary_switch_threshold"]))
        return real_fn(*args, **kwargs)

    monkeypatch.setattr(policy, "has_healthy_target_account", _spy)
    la._run_autoswitch_phase3_bounces(
        env.adapter,
        current_switch_epoch=time.time() - 600,
        dry_run=False,
        no_bounce=False,
        max_bounces=1,
        quiet_recheck=0.0,
        herdr=_FakeHerdr(),
    )
    assert seen == [17.0]


def test_cache_fast_path_triggers_live_probe_at_18_pct_weekly_with_floor_15(env, monkeypatch, tmp_path):
    """Cache-Fast-Path (> 20 s alt) bei 18 % Woche und Floor 15 (Schwelle 17) erzwingt eine Live-Probe."""
    _configure_catalog_and_settings(monkeypatch, tmp_path, gemini_floor=0, agy_reserve=15)
    block = _setup_two_slots(env, active="acc1", switch_epoch=time.time() - 600)
    _write_quotas(
        env,
        active="acc1",
        switch_epoch=block["switch_epoch"],
        updated_epoch=time.time() - 25,
        accounts=[
            _acc_split("acc1", gemini_w=18, gemini_5h=84, claude_w=80, claude_5h=100, weekly_reset=RESET_EARLIER, is_active=True),
            _acc_split("acc2", gemini_w=99, gemini_5h=100, claude_w=99, claude_5h=100, weekly_reset=RESET_LATER),
        ],
    )
    set_usage(env, {
        "a@example.test": tsv(84, 18, 100, 80, resetw=RESET_EARLIER),
        "b@example.test": tsv(100, 99, 100, 99, resetw=RESET_LATER),
    })

    out = json.loads(la.cmd_auto_switch(env.adapter, as_json=True, no_bounce=True, max_quota_age=90))
    assert out["probe_used"] is True
    assert out["decision"] == "stay_healthy"
