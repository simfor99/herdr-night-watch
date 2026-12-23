"""Track #755: Routine-Blocker stehen als Zeile auf der System-Tafel, Dringendes bleibt Brief an nr1."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import llm_account as la  # noqa: E402


@pytest.fixture
def aufrufe(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setenv("LLM_ACCOUNT_MOTHR_BIN", "/nirgends/mothr")
    monkeypatch.setattr(la.subprocess, "run", lambda argv, **_kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    return calls


def _eintrag(reason: str, escalated_at: float | None) -> dict:
    return {"reason": reason, "escalated_at": escalated_at}


def test_faellige_stale_panes_ergeben_warn_zeile(aufrufe):
    state = {"blocked": {
        "w1:p2": _eintrag("switch_epoch", 1.0),
        "w1:p1": _eintrag("switch_epoch", 1.0),
        "w1:p3": _eintrag("switch_epoch", None),
        "w1:p4": _eintrag("quota_reached", 1.0),
    }}
    assert la._report_system_board(state) is True
    assert aufrufe == [[
        "/nirgends/mothr", "fleet", "system-board", "report", "--watcher=llm-account", "--source=agy-stale",
        "--status=warn", "--detail=2 blockierte Alt-Panes: w1:p1, w1:p2",
    ]]


def test_ohne_blocker_ist_die_zeile_ok(aufrufe):
    assert la._report_system_board({}) is True
    assert "--status=ok" in aufrufe[0]


def test_nie_rot_damit_die_tafel_keinen_brief_ausloest(aufrufe):
    la._report_system_board({"blocked": {f"w1:p{i}": _eintrag("switch_epoch", 1.0) for i in range(40)}})
    assert "--status=rot" not in aufrufe[0]
    detail = next(a for a in aufrufe[0] if a.startswith("--detail="))
    assert len(detail) <= len("--detail=") + 160


@pytest.mark.parametrize("fehler", [OSError("weg"), subprocess.TimeoutExpired("mothr", 10)])
def test_fehler_der_tafel_stoeren_den_lauf_nicht(monkeypatch, fehler):
    def _wirf(*_a, **_kw):
        raise fehler

    monkeypatch.setenv("LLM_ACCOUNT_MOTHR_BIN", "/nirgends/mothr")
    monkeypatch.setattr(la.subprocess, "run", _wirf)
    assert la._report_system_board({}) is False


def test_leere_binary_variable_schaltet_die_meldung_ab(monkeypatch):
    monkeypatch.setenv("LLM_ACCOUNT_MOTHR_BIN", "")
    monkeypatch.setattr(la.subprocess, "run", lambda *_a, **_kw: pytest.fail("darf nicht laufen"))
    assert la._report_system_board({}) is False
