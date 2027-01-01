"""Gemeinsame Testisolierung für tools/: Kein Test liest die echte rollen.json des Nutzers.

llm_account.py bewertet abgelöste Panes über HERDR_ROLLEN_PATH bzw. ROLLEN_JSON_DEFAULT. Ohne diese Isolierung
hingen die Suiten vom Zustand des Rechners ab, auf dem sie gerade laufen.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_rollen_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDR_ROLLEN_PATH", str(tmp_path / "rollen.json"))
    monkeypatch.setenv("DISPATCH_ROUTING_SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("LLM_ACCOUNT_MOTHR_BIN", "")  # kein Test schreibt auf die echte System-Tafel
