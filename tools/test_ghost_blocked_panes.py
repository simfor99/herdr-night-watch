"""iq-13a207132926: Geschlossene Panes erscheinen nicht mehr unter „Blockierte Alt-Panes“."""

# ruff: noqa: F811  (die Fixture `env` wird aus test_llm_account importiert)

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import llm_account as la  # noqa: E402
from test_llm_account import env, set_usage, tsv, write_account  # noqa: E402,F401

ADAPTER = SimpleNamespace(name="agy", primary_lane="gemini")
SNAPSHOT = {
    "heal": "current",
    "providers": {
        "agy": {
            "active_account": "acc1",
            "accounts": [{
                "id": "acc1",
                "label": "Acc1",
                "auth_state": "ok",
                "lanes": {"gemini": {"weekly_pct": 50, "five_hour_pct": 60}},
            }],
            "effective": {"lanes": {"gemini": {"recommended_slot_fefo": "acc1"}}},
        }
    },
}
KOPF = [
    "Aktiv: acc1 (Heal: current)",
    "  acc1 (Acc1): auth=ok Woche=50% 5h=60%",
    "Empfehlung (FEFO): acc1",
]


class FakeHerdr:
    def __init__(self, *pane_ids: str, fehler: Exception | None = None, panes=None) -> None:
        self.panes = [{"pane_id": p} for p in pane_ids] if panes is None else panes
        self.fehler = fehler
        self.aufrufe = 0

    def pane_list(self):
        self.aufrufe += 1
        if self.fehler is not None:
            raise self.fehler
        return self.panes


class VerbotenesHerdr:
    def pane_list(self):
        pytest.fail("pane_list darf nicht gerufen werden")


@pytest.fixture(autouse=True)
def isoliert(tmp_path, monkeypatch):
    """Kein Test liest die echte blocked-stale.json, das echte Herdr oder /proc."""
    monkeypatch.setenv("LLM_ACCOUNTS_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LLM_ACCOUNTS_PROC", str(tmp_path / "proc"))
    monkeypatch.setattr(la, "HerdrCli", lambda *_a, **_kw: pytest.fail("echtes Herdr"))
    monkeypatch.setattr(la, "scan_agy_processes", lambda *_a, **_kw: [])


def _agy(monkeypatch, *pane_ids: str) -> None:
    monkeypatch.setattr(la, "scan_agy_processes", lambda *_a, **_kw: [{"pane_id": p} for p in pane_ids])


def _eintrag(label: str | None = None, **extra) -> dict:
    return {"tab_label": label, "reason": "switch_epoch", "blockers": [], **extra}


def _schreibe(*pane_ids: str, **maps) -> Path:
    state = la._empty_blocked_stale_state()
    state["blocked"] = {p: _eintrag() for p in pane_ids}
    state.update(maps)
    la.ensure_state()
    la._save_blocked_stale_state(state)
    return la.state_dir() / la.BLOCKED_STALE_FILE


# ---------------------------------------------------------------------------
# Partition und Ermittlung
# ---------------------------------------------------------------------------


def test_partition_trennt_lebende_und_geister_in_map_reihenfolge():
    blocked = {p: _eintrag() for p in ("w1:p4", "w1:p3", "w1:p2", "w1:p1")}
    lebend, geister = la._partition_blocked_entries(blocked, {"w1:p3"}, {"w1:p1"})
    assert [p for p, _ in lebend] == ["w1:p3", "w1:p1"]
    assert [p for p, _ in geister] == ["w1:p4", "w1:p2"]
    assert geister[0][1] is blocked["w1:p4"]


@pytest.mark.parametrize(
    "pane_id,eintrag",
    [("", {}), ("   ", {}), (None, {}), (7, {}), ("w1:p1", None), ("w1:p1", "kaputt")],
)
def test_partition_haelt_unklare_eintraege_fuer_lebend(pane_id, eintrag):
    assert la._partition_blocked_entries({pane_id: eintrag}, set(), set()) == ([(pane_id, eintrag)], [])


@pytest.mark.parametrize("pane_id", [" w1:p1", "w1:p1 ", "w1:p1\n", "\tw1:p1"])
def test_partition_haelt_gepolsterte_pane_id_fuer_lebend(pane_id):
    blocked = {pane_id: _eintrag()}
    assert la._partition_blocked_entries(blocked, {"w1:p1"}, set()) == ([(pane_id, blocked[pane_id])], [])


def test_lebende_panes_liefert_beide_mengen(monkeypatch):
    _agy(monkeypatch, "w1:p2", None, "")
    assert la._living_pane_ids(FakeHerdr("w1:p1")) == ({"w1:p1"}, {"w1:p2"}, None)


def test_lebende_panes_ohne_pane_id_felder_sind_leere_menge():
    assert la._living_pane_ids(FakeHerdr(panes=[{"tab_id": "w1:t1"}])) == (set(), set(), None)


@pytest.mark.parametrize(
    "herdr",
    [
        FakeHerdr(fehler=la.CliError("herdr pane list schlug fehl:\nzweite Zeile", 5)),
        FakeHerdr(fehler=subprocess.TimeoutExpired("herdr", 20)),
        FakeHerdr(panes={"pane_id": "w1:p1"}),
        FakeHerdr(panes=["w1:p1"]),
        FakeHerdr(panes=42),
    ],
    ids=["clierror", "timeout", "dict", "liste-ohne-dicts", "zahl"],
)
def test_lebende_panes_meldet_herdr_fehler_einzeilig(herdr):
    herdr_ids, agy_ids, fehler = la._living_pane_ids(herdr)
    assert (herdr_ids, agy_ids) == (None, None)
    assert fehler and "\n" not in fehler


def test_lebende_panes_meldet_fehler_beim_prozess_scan(monkeypatch):
    def _wirf(*_a, **_kw):
        raise OSError("proc weg")

    monkeypatch.setattr(la, "scan_agy_processes", _wirf)
    assert la._living_pane_ids(FakeHerdr("w1:p1")) == (None, None, "OSError: proc weg")


@pytest.mark.parametrize(
    "roh,erwartet",
    [
        ("\x1b[31mrot\x1b[0m", "[31mrot[0m"),
        ("a\x00b\x07c\x7fd\x9be", "abcde"),
        ("links\u202erechts\u200b!", "linksrechts!"),
        ("  eins\r\nzwei\t\tdrei\u2028vier \x00 fünf  ", "eins zwei drei vier fünf"),
        (42, "42"),
    ],
    ids=["ansi", "c0-c1", "cf", "leerraum", "zahl"],
)
def test_einzeiler_entfernt_steuerzeichen_und_fasst_leerraum_zusammen(roh, erwartet):
    assert la._einzeiler(roh) == erwartet


def test_einzeiler_kappt_auf_limit():
    assert la._einzeiler("x" * 10_000) == "x" * 160
    assert la._einzeiler("abcdef", limit=3) == "abc"
    # Der Rohtext wird zuerst auf das 20-Fache des Limits zugeschnitten.
    assert la._einzeiler("\x00" * 60 + "spät", limit=3) == ""


def test_lebende_panes_saeubert_und_begrenzt_den_fehlertext():
    fehler = la.CliError("\x1b[2J\x07weg\n" + "x" * 10_000, 5)
    grund = la._living_pane_ids(FakeHerdr(fehler=fehler))[2]
    assert grund == "CliError: " + ("[2Jweg " + "x" * 10_000)[:160]


# ---------------------------------------------------------------------------
# Anzeige
# ---------------------------------------------------------------------------


@pytest.fixture
def status(monkeypatch):
    monkeypatch.setattr(la, "fetch_provider_status", lambda *_a, **_kw: SNAPSHOT)

    def _status(herdr, *, as_json: bool = False) -> str:
        return la.cmd_status(ADAPTER, as_json, False, herdr=herdr)

    return _status


def test_status_nur_geister_nennt_sie_in_einer_zeile(status):
    _schreibe("w1:p2", "w1:p1")
    assert status(FakeHerdr()).splitlines() == [
        *KOPF,
        "Geschlossene Alt-Panes ohne lebenden Prozess (2): w1:p1, w1:p2",
    ]


@pytest.mark.parametrize("anzahl,rest", [(20, ""), (25, ", … (+5 weitere)")])
def test_status_begrenzt_die_geister_zeile_auf_20_ids(status, anzahl, rest):
    ids = [f"w1:p{n:02d}" for n in range(1, anzahl + 1)]
    _schreibe(*reversed(ids))
    assert status(FakeHerdr()).splitlines() == [
        *KOPF,
        f"Geschlossene Alt-Panes ohne lebenden Prozess ({anzahl}): {', '.join(ids[:20])}{rest}",
    ]


def test_status_gemischt_zaehlt_nur_lebende(status, monkeypatch):
    _schreibe(blocked={
        "w1:p3": _eintrag(),
        "w1:p2": _eintrag("Bauer", blockers=["focused", "working"]),
        "w1:p1": _eintrag(),
    })
    _agy(monkeypatch, "w1:p1")
    herdr = FakeHerdr("w1:p2")
    assert status(herdr).splitlines() == [
        *KOPF,
        "Blockierte Alt-Panes (2):",
        "  w1:p1 (w1:p1): switch_epoch",
        "  Bauer (w1:p2): focused, working",
        "Geschlossene Alt-Panes ohne lebenden Prozess (1): w1:p3",
    ]
    assert herdr.aufrufe == 1


def test_status_bei_ermittlungsfehler_wie_bisher_plus_hinweis(status):
    _schreibe("w1:p2", "w1:p1", pending_handover={"w1:p9": {"status": "handover_pending"}})
    assert status(FakeHerdr(fehler=la.CliError("herdr weg", 5))).splitlines() == [
        *KOPF,
        "Blockierte Alt-Panes (2):",
        "  w1:p1 (w1:p1): switch_epoch",
        "  w1:p2 (w1:p2): switch_epoch",
        "Offene Drain-Handovers (1):",
        "  w1:p9: status=handover_pending",
        "Hinweis: lebende Panes nicht ermittelbar (CliError: herdr weg); Alt-Panes ungeprüft.",
    ]


def test_status_faengt_auch_unerwartete_ausnahme_aus_dem_prozess_scan(status, monkeypatch):
    def _wirf(*_a, **_kw):
        raise KeyError("pane_id")

    monkeypatch.setattr(la, "scan_agy_processes", _wirf)
    _schreibe("w1:p1")
    assert la._living_pane_ids(FakeHerdr()) == (None, None, "KeyError: 'pane_id'")
    assert status(FakeHerdr()).splitlines() == [
        *KOPF,
        "Blockierte Alt-Panes (1):",
        "  w1:p1 (w1:p1): switch_epoch",
        "Hinweis: lebende Panes nicht ermittelbar (KeyError: 'pane_id'); Alt-Panes ungeprüft.",
    ]


@pytest.mark.parametrize("kaputt", [None, "kaputt", 7, ["x"]], ids=["null", "text", "zahl", "liste"])
def test_status_nennt_unlesbaren_eintrag_und_zaehlt_ihn_als_lebend(status, kaputt):
    _schreibe(blocked={"w1:p2": _eintrag("Bauer"), "w1:p1": kaputt, "w1:p3": _eintrag()})
    assert status(FakeHerdr("w1:p2")).splitlines() == [
        *KOPF,
        "Blockierte Alt-Panes (2):",
        "  w1:p1: Eintrag unlesbar",
        "  Bauer (w1:p2): switch_epoch",
        "Geschlossene Alt-Panes ohne lebenden Prozess (1): w1:p3",
    ]


@pytest.mark.parametrize("kaputt", [None, "kaputt", 7, ["x"]], ids=["null", "text", "zahl", "liste"])
def test_status_nennt_unlesbares_handover_und_zeigt_die_anderen(status, kaputt):
    _schreibe(pending_handover={
        "w1:p3": {"status": "killing"},
        "w1:p2": kaputt,
        "w1:p1": {"status": "handover_pending"},
    })
    assert status(VerbotenesHerdr()).splitlines() == [
        *KOPF,
        "Offene Drain-Handovers (3):",
        "  w1:p1: status=handover_pending",
        "  w1:p2: Eintrag unlesbar",
        "  w1:p3: status=killing",
    ]


@pytest.mark.parametrize(
    "blockers", [7, True, 1.5, "focused", {"focused": True}], ids=["zahl", "bool", "float", "text", "objekt"]
)
def test_status_behandelt_blockers_ohne_liste_wie_leer(status, blockers):
    _schreibe(blocked={
        "w1:p1": _eintrag(blockers=blockers),
        "w1:p2": _eintrag(blockers=blockers, reason=None),
        "w1:p3": _eintrag("Bauer", blockers=["focused", "working"]),
    })
    assert status(FakeHerdr("w1:p1", "w1:p2", "w1:p3")).splitlines() == [
        *KOPF,
        "Blockierte Alt-Panes (3):",
        "  w1:p1 (w1:p1): switch_epoch",
        "  w1:p2 (w1:p2): blocked",
        "  Bauer (w1:p3): focused, working",
    ]


def test_status_ohne_blocker_fragt_herdr_nicht(status):
    _schreibe(pending_handover={"w1:p9": {"status": "killing"}})
    assert status(VerbotenesHerdr()).splitlines() == [
        *KOPF,
        "Offene Drain-Handovers (1):",
        "  w1:p9: status=killing",
    ]


def test_status_json_bleibt_unveraendert(status):
    _schreibe("w1:p1")
    ausgabe = status(VerbotenesHerdr(), as_json=True)
    assert ausgabe == json.dumps(SNAPSHOT, indent=2, ensure_ascii=False)
    assert "Alt-Panes" not in ausgabe and "Hinweis" not in ausgabe


# ---------------------------------------------------------------------------
# Bereinigung
# ---------------------------------------------------------------------------


@pytest.fixture
def tafel(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setenv("LLM_ACCOUNT_MOTHR_BIN", "/nirgends/mothr")
    monkeypatch.setattr(
        la.subprocess, "run", lambda argv, **_kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
    )
    return calls


def _andere_maps() -> dict:
    return {
        "drain_announcements": {"w1:p1": {"agy_pid": 1}},
        "pending_handover": {"w1:p1": {"status": "handover_pending"}},
        "escalated_epochs": {"100": {"reported_keys": ["w1:p1:1:100:stale"]}},
        "nr1_outbox": [{"pane_id": "w1:p1"}],
    }


def test_bereinigung_entfernt_nur_geister(monkeypatch, tafel):
    andere = _andere_maps()
    datei = _schreibe("w1:p1", "w1:p2", "w1:p3", **andere)
    _agy(monkeypatch, "w1:p3")

    ergebnis = la._prune_ghost_blocked_entries(FakeHerdr("w1:p2"))

    assert ergebnis == {"ok": True, "removed": ["w1:p1"], "error": None}
    danach = json.loads(datei.read_text(encoding="utf-8"))
    assert danach["schema"] == "llm-account-blocked-stale-v1"
    assert danach["blocked"] == {"w1:p2": _eintrag(), "w1:p3": _eintrag()}
    assert {k: danach[k] for k in andere} == andere
    assert len(tafel) == 1 and "--status=ok" in tafel[0]


def test_bereinigung_ohne_geister_schreibt_nichts(tafel):
    datei = _schreibe("w1:p1")
    vorher = datei.read_bytes(), datei.stat().st_mtime_ns
    assert la._prune_ghost_blocked_entries(FakeHerdr("w1:p1")) == {"ok": True, "removed": [], "error": None}
    assert (datei.read_bytes(), datei.stat().st_mtime_ns) == vorher
    assert tafel == []


def test_bereinigung_bei_ermittlungsfehler_laesst_datei_bytegleich(tafel):
    datei = _schreibe("w1:p1")
    vorher = datei.read_bytes()
    ergebnis = la._prune_ghost_blocked_entries(FakeHerdr(fehler=la.CliError("herdr weg", 5)))
    assert ergebnis == {"ok": False, "removed": [], "error": "CliError: herdr weg"}
    assert datei.read_bytes() == vorher
    assert tafel == []


def test_bereinigung_ohne_lock_laesst_datei_bytegleich(monkeypatch, tafel):
    datei = _schreibe("w1:p1")
    vorher = datei.read_bytes()
    monkeypatch.setattr(la, "_try_acquire_bounce_lock", lambda: None)
    assert la._prune_ghost_blocked_entries(FakeHerdr()) == {"ok": False, "removed": [], "error": "lock_busy"}
    assert datei.read_bytes() == vorher
    assert tafel == []


def test_bereinigung_schont_eintraege_die_erst_vor_dem_lock_entstanden(monkeypatch, tafel):
    datei = _schreibe("w1:p1")
    echtes_lock = la._try_acquire_bounce_lock

    def _lock_mit_neuem_eintrag():
        _schreibe("w1:p1", "w1:p7")
        return echtes_lock()

    monkeypatch.setattr(la, "_try_acquire_bounce_lock", _lock_mit_neuem_eintrag)
    assert la._prune_ghost_blocked_entries(FakeHerdr())["removed"] == ["w1:p1"]
    assert list(json.loads(datei.read_text(encoding="utf-8"))["blocked"]) == ["w1:p7"]


@pytest.mark.parametrize("neu", [{"agy_pid": 4711}, {"switch_epoch": 200}], ids=["agy-pid", "epoche"])
def test_bereinigung_schont_wiederverwendete_pane_id_mit_neuem_eintrag(monkeypatch, tafel, neu):
    alt = {"agy_pid": 1, "switch_epoch": 100}
    datei = _schreibe(blocked={"w1:p1": _eintrag(**alt)})
    echtes_lock = la._try_acquire_bounce_lock
    stand: list[bytes] = []

    def _lock_mit_geaendertem_eintrag():
        _schreibe(blocked={"w1:p1": _eintrag(**{**alt, **neu})})
        stand.append(datei.read_bytes())
        return echtes_lock()

    monkeypatch.setattr(la, "_try_acquire_bounce_lock", _lock_mit_geaendertem_eintrag)
    assert la._prune_ghost_blocked_entries(FakeHerdr()) == {"ok": True, "removed": [], "error": None}
    assert datei.read_bytes() == stand[0]
    assert tafel == []


def test_bereinigung_meldet_schreibfehler_und_gibt_lock_frei(monkeypatch, tafel):
    datei = _schreibe("w1:p1")
    vorher = datei.read_bytes()

    def _wirf(*_a, **_kw):
        raise OSError("Platte voll")

    monkeypatch.setattr(la, "atomic_write", _wirf)
    assert la._prune_ghost_blocked_entries(FakeHerdr()) == {"ok": False, "removed": [], "error": "save_failed"}
    assert datei.read_bytes() == vorher
    assert tafel == []
    lock_fd = la._try_acquire_bounce_lock()
    assert lock_fd is not None
    la.os.close(lock_fd)


def _lock_ist_frei() -> bool:
    lock_fd = la._try_acquire_bounce_lock()
    if lock_fd is None:
        return False
    la.os.close(lock_fd)
    return True


def test_bereinigung_meldet_ereignis_und_tafel_erst_nach_dem_lock(monkeypatch):
    _schreibe("w1:p2", "w1:p1", "w1:p3")
    echtes_log = la.log_event
    ereignisse: list[tuple[str, dict, bool]] = []
    tafel_rufe: list[tuple[list[str], bool]] = []

    def _log(event, **fields):
        ereignisse.append((event, fields, _lock_ist_frei()))
        echtes_log(event, **fields)

    monkeypatch.setattr(la, "log_event", _log)
    monkeypatch.setattr(
        la, "_report_system_board", lambda state: tafel_rufe.append((list(state["blocked"]), _lock_ist_frei()))
    )

    entfernt = ["w1:p2", "w1:p1"]
    assert la._prune_ghost_blocked_entries(FakeHerdr("w1:p3"))["removed"] == entfernt

    assert ereignisse == [("prune_ghost_blocked_panes", {"removed": entfernt}, True)]
    assert tafel_rufe == [(["w1:p3"], True)]
    zeilen = (la.state_dir() / la.EVENTS_FILE).read_text(encoding="utf-8").splitlines()
    protokoll = [json.loads(z) for z in zeilen]
    assert [(z["event"], z["removed"]) for z in protokoll] == [("prune_ghost_blocked_panes", entfernt)]


@pytest.mark.parametrize("defekt", ["log_event", "_report_system_board"])
def test_bereinigung_ergebnis_bleibt_bei_fehler_von_ereignis_oder_tafel(monkeypatch, tafel, defekt):
    datei = _schreibe("w1:p1")

    def _wirf(*_a, **_kw):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(la, defekt, _wirf)
    assert la._prune_ghost_blocked_entries(FakeHerdr()) == {"ok": True, "removed": ["w1:p1"], "error": None}
    assert json.loads(datei.read_text(encoding="utf-8"))["blocked"] == {}
    # Der jeweils andere Meldeweg läuft trotzdem.
    if defekt == "log_event":
        assert len(tafel) == 1
    else:
        assert "prune_ghost_blocked_panes" in (la.state_dir() / la.EVENTS_FILE).read_text(encoding="utf-8")


def test_bereinigung_ohne_blocker_fragt_herdr_nicht():
    _schreibe()
    assert la._prune_ghost_blocked_entries(VerbotenesHerdr()) == {"ok": True, "removed": [], "error": None}


def test_sichere_huelse_schluckt_ausnahmen_mit_einer_warnzeile(monkeypatch, capsys):
    def _wirf(*_a, **_kw):
        raise RuntimeError("kaputt\nzweite Zeile")

    monkeypatch.setattr(la, "_prune_ghost_blocked_entries", _wirf)
    assert la._prune_ghost_blocked_entries_safe(FakeHerdr()) is None
    assert capsys.readouterr().err.splitlines() == [
        "llm-account: Warnung: Geister-Bereinigung übersprungen (RuntimeError: kaputt zweite Zeile)"
    ]


def test_sichere_huelse_saeubert_und_begrenzt_die_warnzeile(monkeypatch, capsys):
    def _wirf(*_a, **_kw):
        raise RuntimeError("\x1b]0;titel\x07\x00" + "x" * 10_000)

    monkeypatch.setattr(la, "_prune_ghost_blocked_entries", _wirf)
    la._prune_ghost_blocked_entries_safe(FakeHerdr())
    grund = ("]0;titel" + "x" * 10_000)[:160]
    assert capsys.readouterr().err == (
        f"llm-account: Warnung: Geister-Bereinigung übersprungen (RuntimeError: {grund})\n"
    )


# ---------------------------------------------------------------------------
# Aufrufstelle im Auto-Switch
# ---------------------------------------------------------------------------


@pytest.fixture
def konto(env, monkeypatch):
    write_account(env.live, "a@example.test")
    assert la.main(["save", "agy", "acc1", "--label", "Acc1"]) == 0
    set_usage(env, {"a@example.test": tsv(90, 90, 90, 90)})
    return env


@pytest.mark.parametrize(
    "optionen,herdr,erwartet",
    [
        ({}, FakeHerdr(), 1),
        ({"dry_run": True}, FakeHerdr(), 0),
        ({"no_bounce": True}, FakeHerdr(), 0),
        ({}, None, 0),  # ohne Herdr-Hülle und mit fremdem /proc
    ],
    ids=["normal", "dry-run", "no-bounce", "fremdes-proc"],
)
def test_auto_switch_bereinigt_hoechstens_einmal_je_lauf(konto, monkeypatch, optionen, herdr, erwartet):
    aufrufe: list[object] = []
    monkeypatch.setattr(la, "_prune_ghost_blocked_entries_safe", aufrufe.append)
    la.cmd_auto_switch(konto.adapter, herdr=herdr, **optionen)
    assert len(aufrufe) == erwartet


@pytest.mark.parametrize("wechsel", [False, True], ids=["stay", "switched"])
def test_auto_switch_bereinigt_ganz_am_ende_des_laufs(konto, monkeypatch, wechsel):
    if wechsel:
        write_account(konto.live, "b@example.test")
        assert la.main(["save", "agy", "acc2", "--label", "Acc2"]) == 0
        assert la.main(["use", "agy", "acc1"]) == 0
        set_usage(konto, {"a@example.test": tsv(1, 1, 90, 90), "b@example.test": tsv(90, 90, 90, 90)})
    ablauf: list[str] = []

    def _spur(name: str) -> None:
        echt = getattr(la, name)

        def _huelle(*args, **kwargs):
            ergebnis = echt(*args, **kwargs)
            ablauf.append(name)
            return ergebnis

        monkeypatch.setattr(la, name, _huelle)

    for name in (
        "_evaluate_auto_switch_decision",
        "_switch_slot_locked",
        "_run_autoswitch_phase3_bounces",
        "_record_auto_switch_delta",
        "_prune_provider_logs_safe",
    ):
        _spur(name)

    def _bereinigen(_herdr):
        fd = la.os.open(la.state_dir() / "switch.lock", la.os.O_RDWR)
        try:
            la.fcntl.flock(fd, la.fcntl.LOCK_EX | la.fcntl.LOCK_NB)  # wirft, falls Phase 2 noch sperrt
        finally:
            la.os.close(fd)
        ablauf.append("bereinigung")

    monkeypatch.setattr(la, "_prune_ghost_blocked_entries_safe", _bereinigen)
    # `use` im Aufbau setzt eine frische Epoche; cooldown=0 lässt den Wechsel trotzdem zu.
    ergebnis = json.loads(la.cmd_auto_switch(konto.adapter, as_json=True, herdr=FakeHerdr(), cooldown=0))

    assert ergebnis["decision"] == ("switched" if wechsel else "stay_healthy")
    assert ablauf.count("bereinigung") == 1
    assert ablauf.count("_switch_slot_locked") == int(wechsel)
    assert ablauf.count("_record_auto_switch_delta") == int(wechsel)
    # Die Spur vermerkt einen Namen erst nach der Rückkehr: Delta und Log-Pflege sind dann fertig.
    ende = ["_run_autoswitch_phase3_bounces"]
    if wechsel:
        ende.append("_record_auto_switch_delta")
    ende += ["_prune_provider_logs_safe", "bereinigung"]
    assert ablauf[-len(ende) :] == ende


def test_auto_switch_bereinigt_nicht_bei_fruehem_ruecksprung_aus_phase2(konto, monkeypatch):
    la.cmd_auto_switch(konto.adapter, herdr=FakeHerdr())  # füllt den Quota-Cache
    echter_status = la.fetch_provider_status
    echter_check = la._cache_snapshot_matches_block
    pruefungen: list[bool] = []
    abrufe: list[bool] = []

    def _check(*args, **kwargs):
        ok, alter = echter_check(*args, **kwargs)
        pruefungen.append(ok)
        # Erste Prüfung (Phase 1) gilt; unter dem Lock in Phase 2 ist der Cache veraltet.
        return ok and len(pruefungen) == 1, alter

    def _status(*args, **kwargs):
        abrufe.append(True)
        return {**echter_status(*args, **kwargs), "registry_changed": True}

    aufrufe: list[object] = []
    monkeypatch.setattr(la, "_cache_snapshot_matches_block", _check)
    monkeypatch.setattr(la, "fetch_provider_status", _status)
    monkeypatch.setattr(la, "_prune_ghost_blocked_entries_safe", aufrufe.append)

    ergebnis = json.loads(la.cmd_auto_switch(konto.adapter, as_json=True, herdr=FakeHerdr()))

    assert ergebnis["decision"] == "skipped_registry_changed"
    assert (len(pruefungen), len(abrufe)) == (2, 1)  # der Abruf stammt aus Phase 2, nicht aus Phase 1
    assert aufrufe == []


def test_auto_switch_ergebnis_bleibt_bei_bereinigungsfehler_gleich(konto, monkeypatch):
    def _lauf() -> dict:
        ergebnis = json.loads(la.cmd_auto_switch(konto.adapter, as_json=True, herdr=FakeHerdr()))
        return {k: ergebnis[k] for k in ("decision", "active_account", "bounces", "bounce_summary")}

    ohne_fehler = _lauf()

    def _wirf(*_a, **_kw):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(la, "_prune_ghost_blocked_entries", _wirf)
    assert _lauf() == ohne_fehler


# ---------------------------------------------------------------------------
# Schutzgrenze
# ---------------------------------------------------------------------------


def test_wechselpolitik_bleibt_unveraendert():
    assert la.DRAIN_ZERO_THRESHOLD_PCT == 2
