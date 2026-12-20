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
import sys
import time
from pathlib import Path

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
