"""Regressionstests für abgelöste Alt-Panes: superseded_pane, --direkt, --ring-class und 60-Minuten-Eskalation."""

# ruff: noqa: F811  (pytest-Fixtures werden aus test_bounce_stale/test_drain_bounce/test_llm_account importiert)

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import llm_account as la  # noqa: E402
from test_bounce_stale import (  # noqa: E402,F401  (Fixtures und Helfer)
    BTIME,
    EMPTY_SCREEN,
    SWITCH_EPOCH,
    FakeHerdr,
    add_agy,
    chat_args,
    fake_chat,
    pane,
    world,
)
from test_drain_bounce import _write_fake_proc, fake_env  # noqa: E402,F401
from test_llm_account import env  # noqa: E402,F401

AD = la.ADAPTERS["agy"]
NOW = 1_800_000_000.0
SUPERSEDED_PANE = "w9:p1"
SUCCESSOR_PANE = "w9:p9"
DAY = 86400.0
QUOTA_SCREEN = EMPTY_SCREEN + "Individual quota reached. Please upgrade.\n"


@pytest.fixture(autouse=True)
def rollen(tmp_path, monkeypatch):
    """Isoliert rollen.json: Ohne diese Datei ist keine Pane abgelöst (kein Lesezugriff auf die echte Registry)."""
    path = tmp_path / "rollen.json"
    monkeypatch.setenv("HERDR_ROLLEN_PATH", str(path))
    return path


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _write_rollen(path: Path, data) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _redirect_for(pane_id: str, *, bis_epoch: float | None = NOW - DAY, to_pane_id: str | None = SUCCESSOR_PANE) -> dict:
    """rollen.json-Form mit genau einem Redirect für `pane_id` und einer aktiven, unbeteiligten Rolle."""
    entry: dict = {"to_pane_id": to_pane_id}
    if bis_epoch is not None:
        entry["bis"] = _iso(bis_epoch)
    return {"pane_redirects": {pane_id: entry}, "rollen": {"nr1": {"pane_id": "w0:p0"}}}


def _redirect(*, bis_epoch: float | None = NOW - DAY, to_pane_id: str | None = SUCCESSOR_PANE) -> dict:
    return _redirect_for(SUPERSEDED_PANE, bis_epoch=bis_epoch, to_pane_id=to_pane_id)


def _add_agy_with_tab(proc, pid, pane_id, *, tab_id: str | None, start_epoch: float, cwd) -> None:
    """agy-Prozess wie add_agy, aber mit wählbarem HERDR_TAB_ID (None: Tab nur über die Pane-Liste findbar)."""
    entry = proc / str(pid)
    entry.mkdir()
    (entry / "cmdline").write_bytes(b"/usr/local/bin/agy\0")
    ticks = os.sysconf("SC_CLK_TCK")
    after = ["S"] + ["0"] * 18 + [str(int((start_epoch - BTIME) * ticks))] + ["0"] * 5
    (entry / "stat").write_text(f"{pid} (agy) " + " ".join(after) + "\n", encoding="utf-8")
    environ = f"HERDR_PANE_ID={pane_id}\0" + (f"HERDR_TAB_ID={tab_id}\0" if tab_id else "")
    (entry / "environ").write_bytes(environ.encode())
    os.symlink(cwd, entry / "cwd")


# ---------------------------------------------------------------------------
# 1. _is_superseded_pane und _load_rollen_registry_safe
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label", ["[abgelöst] Alt-Pane", "[ABGELÖST] Alt-Pane", "  [abgelöst]", "[abgelöst]"])
def test_label_prefix_marks_pane_superseded_without_rollen(label):
    assert la._is_superseded_pane(SUPERSEDED_PANE, label, rollen_data={}) is True


@pytest.mark.parametrize("label", [None, "", "   ", "abgelöst Alt", "[abgeloest] Alt", "Builder [abgelöst]", "bauer"])
def test_other_or_missing_labels_are_not_superseded_without_redirect(label):
    assert la._is_superseded_pane(SUPERSEDED_PANE, label, rollen_data={}) is False


def test_label_check_ignores_non_string_labels():
    assert la._is_superseded_pane(SUPERSEDED_PANE, "[abgelöst] Alt", rollen_data={}) is True
    assert la._is_superseded_pane(SUPERSEDED_PANE, None, rollen_data={}) is False
    assert la._is_superseded_pane(SUPERSEDED_PANE, 0, rollen_data={}) is False


@pytest.mark.parametrize(
    "bis_epoch",
    [NOW - DAY, NOW - (7 * DAY - 1), NOW, NOW + DAY],
    ids=["vor-1-tag", "knapp-unter-7-tagen", "jetzt", "zukunft"],
)
def test_valid_redirect_within_seven_days_marks_pane_superseded(rollen, bis_epoch):
    _write_rollen(rollen, _redirect(bis_epoch=bis_epoch))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is True


def test_redirect_exactly_at_ttl_boundary_is_still_valid(rollen):
    assert la.SUPERSEDED_REDIRECT_TTL_S == 7 * 86400
    _write_rollen(rollen, _redirect(bis_epoch=NOW - la.SUPERSEDED_REDIRECT_TTL_S))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is True


def test_redirect_without_bis_stays_valid(rollen):
    _write_rollen(rollen, _redirect(bis_epoch=None))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is True


@pytest.mark.parametrize("age_s", [7 * DAY + 1, 8 * DAY, 60 * DAY], ids=["7-tage-plus-1s", "8-tage", "60-tage"])
def test_expired_redirect_after_seven_days_is_not_superseded(rollen, age_s):
    _write_rollen(rollen, _redirect(bis_epoch=NOW - age_s))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False


def test_rollback_to_active_role_lifts_the_redirect(rollen):
    """Rollback-Schutz: Läuft die Pane wieder als aktive Rolle, gilt sie nicht mehr als abgelöst."""
    _write_rollen(rollen, {"pane_redirects": _redirect()["pane_redirects"], "rollen": {"nr1": {"pane_id": SUPERSEDED_PANE}}})

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False


@pytest.mark.parametrize("to_pane_id", [None, "", "   ", SUPERSEDED_PANE], ids=["fehlt", "leer", "leerzeichen", "self"])
def test_redirect_without_distinct_target_is_not_superseded(rollen, to_pane_id):
    _write_rollen(rollen, _redirect(to_pane_id=to_pane_id))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False


def test_redirect_for_another_pane_does_not_match(rollen):
    _write_rollen(rollen, _redirect())

    assert la._is_superseded_pane("w9:p2", None, now=NOW) is False


def test_redirect_reads_a_live_label_even_when_the_tab_is_unreadable(rollen):
    """Label und Redirect sind unabhängige Belege: Das Label gilt auch bei abgelaufenem Redirect."""
    _write_rollen(rollen, _redirect(bis_epoch=NOW - 30 * DAY))

    assert la._is_superseded_pane(SUPERSEDED_PANE, "[abgelöst] Alt", now=NOW) is True


@pytest.mark.parametrize(
    "shape",
    ["entries-liste", "entries-strings", "entry-leer", "entry-none"],
)
def test_malformed_redirect_shapes_fail_safe_to_not_superseded(rollen, shape):
    data: dict = {"pane_redirects": {}, "rollen": {"nr1": {"pane_id": "w0:p0"}}}
    if shape == "entries-liste":
        data["pane_redirects"] = [SUPERSEDED_PANE]
    elif shape == "entries-strings":
        data["pane_redirects"] = {SUPERSEDED_PANE: SUCCESSOR_PANE}
    elif shape == "entry-leer":
        data["pane_redirects"] = {SUPERSEDED_PANE: {}}
    else:
        data["pane_redirects"] = {SUPERSEDED_PANE: None}
    _write_rollen(rollen, data)

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False


@pytest.mark.parametrize("bis", ["kein-datum", "", "   ", "2026-13-45T99:99:99Z"])
def test_unparsable_bis_is_treated_like_a_missing_one(rollen, bis):
    """Wie herdr_chat._is_redirect_still_valid: Ein nicht parsebares `bis` zieht die Ablaufprüfung nicht nach sich."""
    _write_rollen(rollen, _redirect())
    data = json.loads(rollen.read_text(encoding="utf-8"))
    data["pane_redirects"][SUPERSEDED_PANE]["bis"] = bis
    rollen.write_text(json.dumps(data), encoding="utf-8")

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is True


@pytest.mark.parametrize(
    "bis",
    ["2026-11-20T08:24:41.338068Z", "2026-12-01T08:00:00+00:00", "2026-12-01T08:00:00Z", "2026-12-01 08:00:00Z"],
    ids=["herdr-form", "iso-offset", "iso-z", "iso-leerzeichen"],
)
def test_bis_accepts_the_iso_forms_written_by_rollen_json(rollen, bis):
    bis_epoch = dt.datetime.fromisoformat(bis.replace("Z", "+00:00")).timestamp()
    _write_rollen(rollen, {"pane_redirects": {SUPERSEDED_PANE: {"to_pane_id": SUCCESSOR_PANE, "bis": bis}}})

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=bis_epoch + la.SUPERSEDED_REDIRECT_TTL_S + 1) is False
    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=bis_epoch + la.SUPERSEDED_REDIRECT_TTL_S) is True


def test_naive_iso_bis_is_read_as_utc(rollen):
    _write_rollen(rollen, {"pane_redirects": {SUPERSEDED_PANE: {"to_pane_id": SUCCESSOR_PANE, "bis": "2027-06-01T08:00:00"}}})
    bis_epoch = dt.datetime(2027, 6, 1, 8, 0, 0, tzinfo=dt.timezone.utc).timestamp()

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=bis_epoch + la.SUPERSEDED_REDIRECT_TTL_S) is True
    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=bis_epoch + la.SUPERSEDED_REDIRECT_TTL_S + 1) is False


@pytest.mark.parametrize("shape", ["dict", "liste"])
def test_rollback_entry_is_honoured_in_dict_and_list_shaped_rollen(rollen, shape):
    """Rollback-Schutz greift auch, wenn `rollen` als Liste vorliegt; Einträge ohne Typ Dict werden ignoriert."""
    rollen_data = ["x", None, {"pane_id": SUPERSEDED_PANE}] if shape == "liste" else {
        "a": "x", "b": None, "c": {"pane_id": SUPERSEDED_PANE},
    }
    _write_rollen(rollen, {"pane_redirects": _redirect()["pane_redirects"], "rollen": rollen_data})

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False


@pytest.mark.parametrize(
    "rollen_data",
    ["x", 5, None, ["x", None], {"a": "x", "b": None}],
    ids=["string", "zahl", "null", "liste", "dict"],
)
def test_rollen_entries_without_a_pane_id_do_not_hide_the_redirect(rollen, rollen_data):
    _write_rollen(rollen, {"pane_redirects": _redirect()["pane_redirects"], "rollen": rollen_data})

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is True


@pytest.mark.parametrize("corruption", ["fehlt", "kaputt", "liste", "symlink", "verzeichnis", "leer"])
def test_missing_or_corrupt_rollen_json_fails_safe(rollen, corruption, tmp_path):
    if corruption == "kaputt":
        rollen.write_text("{kein json", encoding="utf-8")
    elif corruption == "leer":
        rollen.write_text("", encoding="utf-8")
    elif corruption == "liste":
        rollen.write_text("[1, 2, 3]", encoding="utf-8")
    elif corruption == "symlink":
        target = tmp_path / "echte-rollen.json"
        _write_rollen(target, _redirect())
        rollen.symlink_to(target)
    elif corruption == "verzeichnis":
        rollen.mkdir()

    assert la._load_rollen_registry_safe() == {}
    # Kein Label und keine lesbare Registry: nie abgelöst, auch wenn dahinter ein gültiger Redirect steckt.
    assert la._is_superseded_pane(SUPERSEDED_PANE, None, now=NOW) is False
    # Das Label bleibt auch ohne Registry belastbar.
    assert la._is_superseded_pane(SUPERSEDED_PANE, "[abgelöst] Alt", now=NOW) is True


def test_rollen_loader_honors_explicit_path_env_override_and_expanduser(rollen, tmp_path, monkeypatch):
    data = _redirect()
    assert la._load_rollen_registry_safe(rollen) == {}
    env_path = tmp_path / "env-rollen.json"
    _write_rollen(env_path, data)

    monkeypatch.setenv("HERDR_ROLLEN_PATH", str(env_path))
    assert la._load_rollen_registry_safe() == data
    # Ein expliziter Pfad schlägt die Umgebungsvariable.
    assert la._load_rollen_registry_safe(rollen) == {}

    monkeypatch.setenv("HERDR_ROLLEN_PATH", "~/rollen-gibt-es-nicht.json")
    assert la._load_rollen_registry_safe() == {}
    assert la.ROLLEN_JSON_DEFAULT == Path.home() / ".local" / "state" / "herdr" / "rollen.json"


def test_superseded_check_skips_disk_when_rollen_data_is_given(rollen, monkeypatch):
    _write_rollen(rollen, _redirect())

    def _unexpected(*_a, **_kw):
        raise AssertionError("rollen.json darf bei übergebenen Daten nicht gelesen werden")

    monkeypatch.setattr(la, "_load_rollen_registry_safe", _unexpected)

    assert la._is_superseded_pane(SUPERSEDED_PANE, None, rollen_data={}, now=NOW) is False
    assert la._is_superseded_pane(SUPERSEDED_PANE, None, rollen_data=_redirect(), now=NOW) is True
    assert la._is_superseded_pane(SUPERSEDED_PANE, "[abgelöst] Alt", rollen_data={}, now=NOW) is True


def test_superseded_check_without_now_uses_the_wall_clock(rollen):
    _write_rollen(rollen, _redirect(bis_epoch=time.time() - DAY))

    assert la._is_superseded_pane(SUPERSEDED_PANE, None) is True
    _write_rollen(rollen, _redirect(bis_epoch=time.time() - 30 * DAY))
    assert la._is_superseded_pane(SUPERSEDED_PANE, None) is False


# ---------------------------------------------------------------------------
# 2. Phase 3 überspringt abgelöste Panes vor screen_text
# ---------------------------------------------------------------------------

def _run_phase3(herdr, *, dry_run: bool = False):
    return la._run_autoswitch_phase3_bounces(
        AD,
        current_switch_epoch=SWITCH_EPOCH,
        dry_run=dry_run,
        no_bounce=False,
        max_bounces=2,
        quiet_recheck=0.0,
        herdr=herdr,
    )


class _SpyHerdr(FakeHerdr):
    """Zwei Panes mit eigenen Tabs und Screens; Lesezugriffe werden aufgezeichnet."""

    def __init__(self, labels: dict[str, str | None], screens: dict[str, str]):
        panes = [
            {**pane(pane_id="w1:p1", conv=None, status="idle"), "tab_id": "t1", "focused": False},
            {**pane(pane_id="w1:p2", conv=None, status="idle"), "tab_id": "t2", "focused": False},
        ]
        super().__init__(panes, marker=None)
        self.labels = labels
        self.screens = screens
        self.screen_reads: list[str] = []

    def tab_label(self, tab_id):
        return self.labels[tab_id]

    def screen_text(self, pane_id):
        self.screen_reads.append(pane_id)
        return self.screens[pane_id]


def _add_two_stale_agy(world):
    add_agy(world.proc, 4101, "w1:p1", conv=None, start_epoch=BTIME + 100, cwd=world.cwd)
    add_agy(world.proc, 4102, "w1:p2", conv=None, start_epoch=BTIME + 200, cwd=world.cwd)


@pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
@pytest.mark.parametrize("via", ["label", "redirect"])
def test_phase3_skips_superseded_pane_before_screen_text(world, monkeypatch, rollen, dry_run, via):
    _add_two_stale_agy(world)
    labels = {"t1": "bauer", "t2": "bauer"}
    if via == "label":
        labels["t1"] = "[abgelöst] Alt"
    else:
        # Der Nachfolger ist hier sogar die zweite stale Pane: Auch dann bleibt w1:p1 unangetastet.
        _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - DAY, to_pane_id="w1:p2"))
    herdr = _SpyHerdr(labels, {"w1:p1": QUOTA_SCREEN, "w1:p2": QUOTA_SCREEN})
    messages: list[tuple[str, str, dict]] = []
    forbidden_calls: list[str] = []

    def _forbidden(name):
        def _inner(*_a, **_kw):
            forbidden_calls.append(name)
            raise AssertionError(f"{name} darf für eine abgelöste Pane nicht laufen")
        return _inner

    monkeypatch.setattr(la, "_send_herdr_message", lambda t, x, **kw: messages.append((t, x, kw)) or (True, "sent"))
    monkeypatch.setattr(la, "_attempt_drain_bounce", _forbidden("_attempt_drain_bounce"))
    monkeypatch.setattr(la, "_record_and_maybe_escalate_blocked_pane", _forbidden("_record_and_maybe_escalate_blocked_pane"))
    planned: list[str] = []

    def _fake_plan(_adapter, pane_id, _herdr, **_kw):
        planned.append(pane_id)
        return {
            "pane_id": pane_id, "pid": 4102, "conversation_id": None, "cwd": world.cwd, "tab_label": "bauer",
            "tab_id": "t2", "recommended_action": "in_place_resume", "blockers": [], "live_blockers": [],
            "active_descendants": [], "large_db_warning": False, "pane_status": "idle",
        }

    executed: list[str] = []
    monkeypatch.setattr(la, "plan_bounce", _fake_plan)
    monkeypatch.setattr(la, "execute_bounce", lambda _a, pl, _h, **_kw: executed.append(pl["pane_id"]) or {
        "pane_id": pl["pane_id"], "pid": 4102, "status": "ok", "new_pid": 5002, "stage": "start",
        "wakeup_sent": False, "wakeup_status": "disabled",
    })

    bounces, summary = _run_phase3(herdr, dry_run=dry_run)

    assert summary["stale_count"] == 2
    assert [b for b in bounces if b.get("pane_id") == "w1:p1"] == [
        {"pane_id": "w1:p1", "pid": 4101, "status": "skipped", "reason": "superseded_pane"}
    ]
    assert herdr.screen_reads == ["w1:p2"]
    assert planned == ["w1:p2"]
    assert executed == ([] if dry_run else ["w1:p2"])
    assert forbidden_calls == []
    assert messages == []
    assert summary["executed"] == (0 if dry_run else 1)
    other = next(b for b in bounces if b.get("pane_id") == "w1:p2")
    assert other["status"] == ("planned" if dry_run else "ok")


def test_phase3_superseded_skip_does_not_consume_the_bounce_budget(world, monkeypatch, rollen):
    _add_two_stale_agy(world)
    _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - DAY))
    herdr = _SpyHerdr({"t1": None, "t2": "bauer"}, {"w1:p1": QUOTA_SCREEN, "w1:p2": EMPTY_SCREEN})
    monkeypatch.setattr(la, "_send_herdr_message", lambda *_a, **_kw: pytest.fail("keine Nachricht erlaubt"))
    monkeypatch.setattr(la, "execute_bounce", lambda *_a, **_kw: pytest.fail("kein Bounce erlaubt"))
    monkeypatch.setattr(la, "plan_bounce", lambda _a, _p, _h, **_kw: {
        "pane_id": "w1:p2", "pid": 4102, "tab_label": "bauer", "recommended_action": "herdr-mutter-kind",
        "blockers": ["conversation_uuid_collision"], "live_blockers": [],
        "active_descendants": [], "pane_status": "idle", "cwd": world.cwd,
    })

    bounces, summary = la._run_autoswitch_phase3_bounces(
        AD, current_switch_epoch=SWITCH_EPOCH, dry_run=False, no_bounce=False, max_bounces=1,
        quiet_recheck=0.0, herdr=herdr,
    )

    assert [b["status"] for b in bounces] == ["skipped", "skipped"]
    assert bounces[0]["reason"] == "superseded_pane"
    assert summary["stopped_reason"] is None
    # Die Alt-Pane taucht in keinem Eskalations- oder Drain-Zustand auf; die andere Pane wird weiter geführt.
    state = la._load_blocked_stale_state()
    assert "w1:p1" not in (state.get("blocked") or {})
    assert "w1:p1" not in (state.get("drain_announcements") or {})
    assert "w1:p2" in (state.get("blocked") or {})


def test_phase3_unreadable_tab_label_does_not_skip_a_pane_without_redirect(world, monkeypatch):
    add_agy(world.proc, 4101, "w1:p1", conv=None, start_epoch=BTIME + 100, cwd=world.cwd)

    class _BrokenTabHerdr(_SpyHerdr):
        def tab_label(self, tab_id):
            raise la.CliError("tab unavailable")

    herdr = _BrokenTabHerdr({}, {"w1:p1": QUOTA_SCREEN})
    monkeypatch.setattr(la, "plan_bounce", lambda _a, _p, _h, **_kw: {
        "recommended_action": "herdr-mutter-kind", "blockers": [], "live_blockers": [],
        "active_descendants": [], "pane_status": "idle", "cwd": world.cwd,
    })

    bounces, _summary = _run_phase3(herdr)

    assert herdr.screen_reads == ["w1:p1"]
    assert [b["status"] for b in bounces] == ["skipped"]
    assert all(b.get("reason") != "superseded_pane" for b in bounces)


def test_phase3_reads_the_rollen_registry_once_per_run(world, monkeypatch, rollen):
    _add_two_stale_agy(world)
    _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - DAY))
    loads: list[int] = []
    real_loader = la._load_rollen_registry_safe

    def _counting_loader(*_a, **_kw):
        loads.append(1)
        return real_loader(*_a, **_kw)

    monkeypatch.setattr(la, "_load_rollen_registry_safe", _counting_loader)
    monkeypatch.setattr(la, "plan_bounce", lambda _a, _p, _h, **_kw: {
        "recommended_action": "herdr-mutter-kind", "blockers": [], "live_blockers": [],
        "active_descendants": [], "pane_status": "idle", "cwd": world.cwd,
    })

    bounces, _summary = _run_phase3(_SpyHerdr({"t1": None, "t2": "bauer"}, {"w1:p2": QUOTA_SCREEN}))

    assert [b.get("reason") for b in bounces] == ["superseded_pane", None]
    assert len(loads) == 1


# ---------------------------------------------------------------------------
# 3. guard_blockers schützt direkte Bounces und die Frischprüfung vor /exit
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("via", ["label", "redirect"])
def test_plan_bounce_blocks_superseded_pane(world, rollen, via):
    add_agy(world.proc, 4242, "w1:p1", cwd=world.cwd)
    if via == "redirect":
        _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - DAY))
    herdr = FakeHerdr([pane()], tab="[abgelöst] Alt" if via == "label" else "bauer")

    plan = la.plan_bounce(AD, "w1:p1", herdr, proc=world.proc, reason="switch_epoch")

    assert "superseded_pane" in plan["blockers"]
    assert plan["recommended_action"] == "herdr-mutter-kind"
    assert plan["resume_cmd"] is None


@pytest.mark.parametrize("label", ["bauer", "architekt", "[abgelöst]"])
def test_plan_bounce_keeps_regular_panes_bounceable(world, rollen, label):
    add_agy(world.proc, 4242, "w1:p1", cwd=world.cwd)
    # Abgelaufener Redirect allein ist kein Beleg mehr.
    _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - 30 * DAY))
    if label == "[abgelöst]":
        _write_rollen(rollen, {"rollen": {"nr1": {"pane_id": "w0:p0"}}})

    plan = la.plan_bounce(AD, "w1:p1", FakeHerdr([pane()], tab=label), proc=world.proc, reason="switch_epoch")

    assert ("superseded_pane" in plan["blockers"]) is (label == "[abgelöst]")
    assert (plan["recommended_action"] == "in_place_resume") is (label != "[abgelöst]")


def test_execute_bounce_refuses_fail_closed_when_redirect_appears_after_planning(world, rollen):
    add_agy(world.proc, 4242, "w1:p1", cwd=world.cwd)
    herdr = FakeHerdr([pane()], tab="bauer")
    plan = la.plan_bounce(AD, "w1:p1", herdr, proc=world.proc, reason="switch_epoch")
    assert plan["recommended_action"] == "in_place_resume"
    _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time() - DAY))

    with pytest.raises(la.CliError, match="superseded_pane"):
        la.execute_bounce(AD, plan, herdr, proc=world.proc)

    assert herdr.calls == []


def test_execute_bounce_refuses_superseded_label_in_fresh_check(world):
    add_agy(world.proc, 4242, "w1:p1", cwd=world.cwd)
    plan = la.plan_bounce(AD, "w1:p1", FakeHerdr([pane()], tab="bauer"), proc=world.proc, reason="switch_epoch")
    herdr = FakeHerdr([pane()], tab="[abgelöst] Alt")

    with pytest.raises(la.CliError, match="superseded_pane"):
        la.execute_bounce(AD, plan, herdr, proc=world.proc)

    assert herdr.calls == []


# ---------------------------------------------------------------------------
# 4. _wakeup und execute_bounce übergeben --direkt und --ring-class
# ---------------------------------------------------------------------------

def _chat_call(fake) -> list[str]:
    args = chat_args(fake)
    return args[args.index("send"):] if args else []


def _flags_before_target(call: list[str], target: str) -> list[str]:
    return call[: call.index(target)]


def test_wakeup_sends_direkt_with_default_ring_class_normal(fake_chat):
    result = la._wakeup(FakeHerdr([pane()]), "w1:p1", 1, 1, 0)

    assert result["wakeup_status"] == "working_seen"
    call = _chat_call(fake_chat)
    assert call[:2] == ["send", "--durable"]
    assert _flags_before_target(call, "w1:p1")[-3:] == ["--direkt", "--ring-class", "normal"]
    assert call[-2] == "w1:p1"
    assert "--no-ring" not in call


@pytest.mark.parametrize("ring_class", ["dringend", "normal", "sofort", "stumm"])
def test_wakeup_passes_explicit_ring_class(fake_chat, ring_class):
    la._wakeup(FakeHerdr([pane()]), "w1:p1", 1, 1, 0, ring_class=ring_class)

    call = _chat_call(fake_chat)
    assert _flags_before_target(call, "w1:p1")[-3:] == ["--direkt", "--ring-class", ring_class]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [("quota_reached", "dringend"), ("auth_401", "dringend"), ("switch_epoch", "normal")],
)
def test_execute_bounce_wakes_quota_and_auth_urgently_and_switch_epoch_normal(world, monkeypatch, reason, expected):
    wakeups: list[dict] = []

    def _fake_wakeup(_herdr, _pane_id, *_a, **kw):
        wakeups.append(kw)
        return {"wakeup_sent": True, "wakeup_status": "working_seen"}

    monkeypatch.setattr(la, "_fresh_blockers", lambda *_a, **_kw: [])
    monkeypatch.setattr(la, "_quiet_snapshot", lambda *_a, **_kw: ("", []))
    monkeypatch.setattr(la, "heal_locked", lambda *_a, **_kw: "current")
    monkeypatch.setattr(la, "record_bounce_attempt", lambda *_a, **_kw: None)
    monkeypatch.setattr(la, "_bounce_steps", lambda *_a, **_kw: {"status": "ok", "new_pid": 5001, "stage": "start"})
    monkeypatch.setattr(la, "_wakeup", _fake_wakeup)
    plan = {
        "recommended_action": "in_place_resume", "pane_id": "w1:p1", "pid": 4242, "conversation_id": None,
        "switch_epoch": SWITCH_EPOCH, "allow_focused": False, "source": None, "replay_msg_ids": [], "cwd": world.cwd,
        "reason": reason, "timer_only_bounce": False,
    }

    result = la.execute_bounce(AD, plan, FakeHerdr([pane()]), proc=world.proc)

    assert result["status"] == "ok"
    assert [w["ring_class"] for w in wakeups] == [expected]


# ---------------------------------------------------------------------------
# 5. _send_herdr_message: --direkt nur an physische pane_id-Ziele
# ---------------------------------------------------------------------------

def test_send_herdr_message_passes_direkt_and_ring_class_before_target(fake_chat):
    ok, detail = la._send_herdr_message("w1:p7", "Text", betreff="B", direkt=True, ring_class="dringend")

    assert (ok, detail) == (True, "sent")
    call = _chat_call(fake_chat)
    assert call[-2:] == ["w1:p7", "Text"]
    assert _flags_before_target(call, "w1:p7")[-3:] == ["--direkt", "--ring-class", "dringend"]
    assert "--no-ring" in call


def test_send_herdr_message_without_direkt_keeps_redirects_active(fake_chat):
    ok, _detail = la._send_herdr_message("nr1", "Text", betreff="B")

    assert ok is True
    call = _chat_call(fake_chat)
    assert "--direkt" not in call
    assert "--ring-class" not in call
    assert call[-2:] == ["nr1", "Text"]


@pytest.mark.parametrize("direkt", [True, False], ids=["direkt", "redirect"])
def test_send_herdr_message_ring_class_works_with_ring_enabled(fake_chat, direkt):
    la._send_herdr_message("w1:p7", "Text", betreff="B", no_ring=False, direkt=direkt, ring_class="normal")

    call = _chat_call(fake_chat)
    assert ("--direkt" in call) is direkt
    assert "--no-ring" not in call
    assert _flags_before_target(call, "w1:p7")[-2:] == ["--ring-class", "normal"]


def test_send_herdr_message_defaults_stay_unchanged_for_existing_callers(fake_chat, monkeypatch):
    ok, _detail = la._send_herdr_message("w1:p7", "Text", betreff="B", cwd="/tmp")

    assert ok is True
    call = _chat_call(fake_chat)
    assert "--direkt" not in call
    assert "--ring-class" not in call
    assert "--no-ring" in call
    assert call[call.index("--art") + 1] == "nachricht"


def test_send_herdr_message_failure_is_reported_not_raised(fake_chat, monkeypatch):
    monkeypatch.setenv("FAKE_CHAT_FAIL", "1")

    ok, detail = la._send_herdr_message("w1:p7", "Text", betreff="B", direkt=True, ring_class="dringend")

    assert ok is False
    assert detail.startswith("send_failed: exit")


def test_drain_handover_goes_direkt_to_the_physical_pane(world, fake_chat, monkeypatch):
    monkeypatch.setattr(la, "_load_blocked_stale_state", lambda: {
        "schema": la.BLOCKED_STALE_SCHEMA, "version": 1,
        "pending_handover": {"w1:p7": {
            "status": "handover_pending", "created_at": time.time(), "attempts": 0,
            "stopped_processes": [{"pid": 2000, "cmd": "uvicorn"}], "cwd": world.cwd,
        }},
    })

    assert la._flush_pending_handovers_if_any() == 1

    call = _chat_call(fake_chat)
    assert call[-2] == "w1:p7"
    assert "--direkt" in call
    assert call[call.index("--betreff") + 1] == la.DRAIN_HANDOVER_BETREFF


def test_drain_warning_goes_direkt_to_the_physical_pane(fake_env, monkeypatch):
    _write_fake_proc(fake_env.proc, 1000, ppid=1, name="agy", argv=["agy", "--conversation", "conv-1"], pgid=1000)
    _write_fake_proc(
        fake_env.proc, 2000, ppid=1000, name="uvicorn", argv=["uvicorn", "app.main:app"], pgid=2000, write_bytes=512,
    )
    sends: list[tuple[str, dict]] = []

    def _record(target, _text, **kw):
        sends.append((target, kw))
        return True, "sent"

    monkeypatch.setattr(la, "_send_herdr_message", _record)
    descendants = la.find_active_descendants(fake_env.proc, 1000, clk_tck=100)
    plan = {
        "pane_id": "w6GZ:p2", "pid": 1000, "conversation_id": "conv-1", "cwd": "/tmp", "tab_label": "#313 Bau",
        "recommended_action": "herdr-mutter-kind", "blockers": ["active_or_hung_descendant"],
        "active_descendants": descendants,
    }

    outcome, payload = la._attempt_drain_bounce(
        AD,
        herdr_cli=FakeHerdr([pane(pane_id="w6GZ:p2", conv=None)], marker=None),
        proc=fake_env.proc,
        pane_id="w6GZ:p2",
        stale={"pane_id": "w6GZ:p2", "pid": 1000, "start_epoch": 1500.0},
        plan=plan,
        screen="> \n",
        detected_reason="switch_epoch",
        current_switch_epoch=2000.0,
        quiet_recheck=0.0,
        role_maps=None,
        blocked_state=la._empty_blocked_stale_state(),
        remaining_s_fn=lambda: 100.0,
        reg_block={"active_account": "acc2", "previous_account": "acc1", "previous_switch_epoch": 1000.0},
        quotas_snap={"providers": {"agy": {"accounts": [
            {"id": "acc1", "auth_state": "ok", "lanes": {"gemini": {"weekly_pct": 20, "five_hour_pct": 50}}},
        ]}}},
    )

    assert (outcome, payload["detail"]) == ("skipped", "drain_grace_announced")
    assert [t for t, _kw in sends] == ["w6GZ:p2"]
    assert sends[0][1]["direkt"] is True
    assert sends[0][1]["betreff"] == la.DRAIN_WARN_BETREFF


def test_nr1_escalation_keeps_redirect_handling(world, fake_chat, monkeypatch):
    monkeypatch.setattr(la.time, "time", lambda: NOW)

    la._record_and_maybe_escalate_blocked_pane(
        la._empty_blocked_stale_state(), pane_id="w1:p1", agy_pid=4242, switch_epoch=SWITCH_EPOCH,
        tab_label="bauer", role_profile="bauer", detected_reason="quota_reached", blockers=[],
        active_descendants=[], cwd=world.cwd,
    )

    call = _chat_call(fake_chat)
    assert call[-2] == "nr1"
    assert "--direkt" not in call
    assert call[call.index("--betreff") + 1] == la.DRAIN_ESCALATION_BETREFF


def test_drain_failure_escalation_keeps_redirect_handling(world, fake_chat):
    assert la._escalate_drain_failure_to_nr1("w1:p1", "bauer", [], "bounce_failed", world.cwd) is True

    call = _chat_call(fake_chat)
    assert call[-2] == "nr1"
    assert "--direkt" not in call


def test_every_message_to_a_physical_pane_id_in_the_source_uses_direkt():
    """Strukturcheck: Kein Aufruf mit einer Pane-Variablen als Ziel darf die Umleitung offen lassen."""
    import ast

    tree = ast.parse(Path(la.__file__).read_text(encoding="utf-8"))
    checked = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_send_herdr_message"):
            continue
        target = node.args[0] if node.args else None
        keywords = {kw.arg: kw.value for kw in node.keywords}
        if isinstance(target, ast.Constant) and target.value == "nr1":
            assert "direkt" not in keywords or isinstance(keywords["direkt"], ast.Constant) and \
                keywords["direkt"].value is False
            continue
        assert isinstance(target, ast.Name), ast.unparse(node)
        assert isinstance(keywords.get("direkt"), ast.Constant) and keywords["direkt"].value is True, ast.unparse(node)
        checked += 1
    # Drain-Warnung und Drain-Handover gehen an physische Panes; der gebündelte nr1-Sammelbericht behält die Umleitung.
    all_calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_send_herdr_message"
    ]
    assert checked == 2
    assert len(all_calls) == 3


# ---------------------------------------------------------------------------
# 6. Eskalationsschwelle für regulär working-Panes bei switch_epoch
# ---------------------------------------------------------------------------

DESCENDANT = [{"pid": 2000, "cmd": "uvicorn", "cwd": "/srv", "age_s": 500}]


def _record(monkeypatch, *, reason, status, descendants, age_s, agy_pid=4242, state=None):
    sends: list[str] = []
    monkeypatch.setattr(la.time, "time", lambda: NOW)
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, _x, **_kw: sends.append(t) or (True, "sent"))
    if state is None:
        state = {"blocked": {"w1:p1": {
            "agy_pid": agy_pid, "switch_epoch": SWITCH_EPOCH, "first_seen_epoch": NOW - age_s,
        }}}
    la._record_and_maybe_escalate_blocked_pane(
        state, pane_id="w1:p1", agy_pid=agy_pid, switch_epoch=SWITCH_EPOCH, tab_label="bauer", role_profile="bauer",
        detected_reason=reason, blockers=["Pane nicht bereit"], active_descendants=descendants, cwd=None,
        pane_status=status,
    )
    return sends, state


@pytest.mark.parametrize("age_s", [0, 900, 1000, 3599], ids=["0s", "900s", "1000s", "3599s"])
def test_regular_working_pane_at_switch_epoch_does_not_escalate_within_one_hour(monkeypatch, age_s):
    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=age_s)

    assert sends == []
    assert state["blocked"]["w1:p1"]["escalated_at"] is None


@pytest.mark.parametrize("age_s", [3600, 3601, 7200], ids=["3600s", "3601s", "7200s"])
def test_regular_working_pane_at_switch_epoch_escalates_after_one_hour(monkeypatch, age_s):
    assert la.WORKING_SWITCH_ESCALATE_AFTER_S == 3600.0

    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=age_s)

    assert sends == []  # Tafel statt Brief
    assert state["blocked"]["w1:p1"]["escalated_at"] == NOW


def test_escalated_working_pane_is_not_escalated_twice(monkeypatch):
    state = {"blocked": {"w1:p1": {
        "agy_pid": 4242, "switch_epoch": SWITCH_EPOCH, "first_seen_epoch": NOW - 7200,
        "escalation_key": f"w1:p1:4242:{SWITCH_EPOCH}:stale", "escalated_at": NOW - 100,
    }}}
    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=7200, state=state)

    assert sends == []
    assert state["blocked"]["w1:p1"]["escalated_at"] == NOW - 100


@pytest.mark.parametrize("reason", ["quota_reached", "auth_401"])
@pytest.mark.parametrize("status", ["working", "idle", None], ids=["working", "idle", "unbekannt"])
def test_urgent_reasons_still_escalate_immediately(monkeypatch, reason, status):
    sends, state = _record(monkeypatch, reason=reason, status=status, descendants=[], age_s=5)

    assert sends == ["nr1"]
    assert state["blocked"]["w1:p1"]["escalated_at"] == NOW


@pytest.mark.parametrize("age_s", [900, 1000], ids=["900s", "1000s"])
def test_working_pane_with_active_descendants_keeps_the_15_minute_threshold(monkeypatch, age_s):
    assert la.DRAIN_ESCALATE_AFTER_S == 900.0

    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=DESCENDANT, age_s=age_s)

    assert sends == []
    assert state["blocked"]["w1:p1"]["escalated_at"] == NOW


@pytest.mark.parametrize("age_s", [899, 900], ids=["899s", "900s"])
def test_working_pane_without_descendants_stays_silent_at_the_old_15_minute_threshold(monkeypatch, age_s):
    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=age_s)

    assert sends == []
    assert state["blocked"]["w1:p1"]["escalated_at"] is None


@pytest.mark.parametrize("status", ["idle", "done", None, "", "WORKING", "working "], ids=["idle", "done", "unbekannt", "leer", "gross", "leerzeichen"])
def test_non_working_blocked_panes_keep_the_15_minute_threshold(monkeypatch, status):
    sends, state = _record(monkeypatch, reason="switch_epoch", status=status, descendants=[], age_s=1000)

    assert sends == []
    assert state["blocked"]["w1:p1"]["escalated_at"] == NOW


def test_new_instance_of_the_same_pane_starts_with_a_fresh_first_seen(monkeypatch):
    """Anderer agy-PID auf derselben Pane ist eine neue Instanz: Die Wartezeit beginnt wieder von vorn."""
    state = {"blocked": {"w1:p1": {"agy_pid": 1111, "switch_epoch": SWITCH_EPOCH, "first_seen_epoch": NOW - 7000}}}

    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=7000, state=state)

    assert sends == []
    assert state["blocked"]["w1:p1"]["first_seen_epoch"] == NOW


def test_other_switch_epoch_starts_with_a_fresh_first_seen(monkeypatch):
    state = {"blocked": {"w1:p1": {"agy_pid": 4242, "switch_epoch": SWITCH_EPOCH - 5, "first_seen_epoch": NOW - 7000}}}

    sends, state = _record(monkeypatch, reason="switch_epoch", status="working", descendants=[], age_s=7000, state=state)

    assert sends == []
    assert state["blocked"]["w1:p1"]["first_seen_epoch"] == NOW


def test_escalation_message_names_pane_blockers_and_descendants(monkeypatch):
    texts: list[str] = []
    monkeypatch.setattr(la.time, "time", lambda: NOW)
    monkeypatch.setattr(la, "_send_herdr_message", lambda t, x, **_kw: texts.append(x) or (True, "sent"))

    state = {"blocked": {"w1:p1": {
        "agy_pid": 4242, "switch_epoch": SWITCH_EPOCH, "first_seen_epoch": NOW - 1000,
    }}}
    la._record_and_maybe_escalate_blocked_pane(
        state, pane_id="w1:p1", agy_pid=4242, switch_epoch=SWITCH_EPOCH, tab_label="#7 Bau",
        role_profile="bauer", detected_reason="quota_reached", blockers=["active_or_hung_descendant"],
        active_descendants=DESCENDANT, cwd=None, pane_status="working", extra_detail="not_quiescent",
    )

    assert len(texts) == 1
    assert "#7 Bau (w1:p1, PID 4242)" in texts[0]
    assert "[urgent/quota_reached]: active_or_hung_descendant (not_quiescent)" in texts[0]
    assert "uvicorn" in texts[0]


@pytest.mark.parametrize("status", ["working", "idle"])
def test_phase3_passes_the_plan_pane_status_for_blocked_plans(world, monkeypatch, status):
    add_agy(world.proc, 4103, "w1:p1", conv=None, start_epoch=BTIME + 100, cwd=world.cwd)
    recorded: list[tuple[str | None, list[str]]] = []

    def _recorder(_state, **kw):
        recorded.append((kw.get("pane_status"), kw.get("blockers")))
        return False

    monkeypatch.setattr(la, "_record_and_maybe_escalate_blocked_pane", _recorder)
    monkeypatch.setattr(la, "_attempt_drain_bounce", lambda *_a, **_kw: pytest.fail("kein Drain in diesem Test"))

    def _fake_plan(*_a, **_kw):
        return {
            "pane_id": "w1:p1", "pid": 4103, "tab_label": "bauer", "recommended_action": "herdr-mutter-kind",
            "blockers": ["active_or_hung_descendant", "conversation_uuid_collision"], "live_blockers": [],
            "active_descendants": DESCENDANT, "pane_status": status, "cwd": world.cwd,
            "screen_sha256": "", "role_profile": "bauer", "large_db_warning": False,
        }

    monkeypatch.setattr(la, "plan_bounce", _fake_plan)

    bounces, _summary = _run_phase3(_SpyHerdr({"t1": "bauer", "t2": "bauer"}, {"w1:p1": QUOTA_SCREEN}))

    assert bounces[0]["status"] == "skipped"
    assert recorded == [(status, ["active_or_hung_descendant", "conversation_uuid_collision"])]


def test_phase3_passes_the_plan_pane_status_for_live_blockers(world, monkeypatch):
    add_agy(world.proc, 4103, "w1:p1", conv=None, start_epoch=BTIME + 100, cwd=world.cwd)
    recorded: list[str | None] = []
    monkeypatch.setattr(
        la, "_record_and_maybe_escalate_blocked_pane", lambda _state, **kw: recorded.append(kw.get("pane_status")) or False
    )
    monkeypatch.setattr(la, "plan_bounce", lambda *_a, **_kw: {
        "pane_id": "w1:p1", "pid": 4103, "tab_label": "bauer", "recommended_action": "herdr-mutter-kind",
        "blockers": [], "live_blockers": ["Pane nicht bereit (agent_status 'working')"], "active_descendants": [],
        "pane_status": "working", "cwd": world.cwd,
    })

    bounces, _summary = _run_phase3(_SpyHerdr({"t1": "bauer", "t2": "bauer"}, {"w1:p1": QUOTA_SCREEN}))

    assert bounces[0]["reason"] == "live_blockers"
    assert recorded == ["working"]


# ---------------------------------------------------------------------------
# 7. Frische Panes: nur ein abgelöster Alt-Screen wird bei Treffer übersprungen
# ---------------------------------------------------------------------------

class _FreshHerdr:
    def __init__(self, labels: dict[str, str | None], *, fail_labels: bool = False, fail_panes: bool = False):
        self.labels = labels
        self.fail_labels = fail_labels
        self.fail_panes = fail_panes
        self.screen_reads: list[str] = []
        self.label_reads: list[str] = []

    def pane_list(self):
        if self.fail_panes:
            raise la.CliError("pane list unavailable")
        return [{"pane_id": "w1:p1", "tab_id": "t1"}, {"pane_id": "w1:p2", "tab_id": "t2"}]

    def tab_label(self, tab_id):
        self.label_reads.append(tab_id)
        if self.fail_labels:
            raise la.CliError("tab unavailable")
        return self.labels[tab_id]

    def screen_text(self, pane_id):
        self.screen_reads.append(pane_id)
        if pane_id == "w1:p3":
            raise la.CliError("screen unavailable")
        return QUOTA_SCREEN


FRESH_EPOCH = BTIME + 500


def test_fresh_quota_reached_skips_only_the_superseded_label_on_match(world):
    # Tab von w1:p1 kommt aus /proc, Tab von w1:p2 nur über die Pane-Liste.
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id="t1", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    _add_agy_with_tab(world.proc, 6002, "w1:p2", tab_id=None, start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    herdr = _FreshHerdr({"t1": "[abgelöst] Alt", "t2": "bauer"})

    assert la._detect_fresh_active_quota_reached(world.proc, float(FRESH_EPOCH), herdr=herdr) == ["w1:p2"]
    assert sorted(herdr.screen_reads) == ["w1:p1", "w1:p2"]
    assert sorted(herdr.label_reads) == ["t1", "t2"]


def test_fresh_quota_reached_reads_no_tab_label_without_a_match(world):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id="t1", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    herdr = _FreshHerdr({"t1": "[abgelöst] Alt"}, fail_labels=True)
    real_screen = herdr.screen_text
    monkey = pytest.MonkeyPatch()
    monkey.setattr(herdr, "screen_text", lambda pane_id: (real_screen(pane_id), EMPTY_SCREEN)[1])
    try:
        assert la._detect_fresh_active_quota_reached(world.proc, float(FRESH_EPOCH), herdr=herdr) == []
    finally:
        monkey.undo()
    assert herdr.screen_reads == ["w1:p1"]
    assert herdr.label_reads == []


def test_fresh_quota_reached_ignores_a_redirect_without_superseded_label(world, rollen):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id="t1", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    # Gültiger Redirect ohne Label: Frische Prozesse werden nicht pauschal über rollen.json geblockt.
    _write_rollen(rollen, _redirect_for("w1:p1", bis_epoch=time.time()))

    assert la._detect_fresh_active_quota_reached(
        world.proc, float(FRESH_EPOCH), herdr=_FreshHerdr({"t1": "bauer"})
    ) == ["w1:p1"]


def test_fresh_quota_reached_never_reads_rollen_json_from_disk(world, monkeypatch):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id="t1", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)

    def _unexpected(*_a, **_kw):
        raise AssertionError("rollen.json darf für frische Panes nicht gelesen werden")

    monkeypatch.setattr(la, "_load_rollen_registry_safe", _unexpected)

    assert la._detect_fresh_active_quota_reached(
        world.proc, float(FRESH_EPOCH), herdr=_FreshHerdr({"t1": "[abgelöst] Alt"})
    ) == []
    assert la._detect_fresh_active_quota_reached(
        world.proc, float(FRESH_EPOCH), herdr=_FreshHerdr({"t1": "bauer"})
    ) == ["w1:p1"]


@pytest.mark.parametrize("broken", ["tab_unlesbar", "pane_liste_unlesbar", "tab_id_unbekannt"])
def test_fresh_quota_reached_label_errors_do_not_block_a_fresh_pane(world, broken):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id=None, start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    herdr = _FreshHerdr(
        {"t1": "[abgelöst] Alt"}, fail_labels=(broken == "tab_unlesbar"), fail_panes=(broken == "pane_liste_unlesbar")
    )
    if broken == "tab_id_unbekannt":
        herdr.pane_list = lambda: [{"pane_id": "w1:p1"}]

    # Ohne lesbaren `[abgelöst]`-Beleg gilt die frische Pane weiter als Treffer.
    assert la._detect_fresh_active_quota_reached(world.proc, float(FRESH_EPOCH), herdr=herdr) == ["w1:p1"]
    assert herdr.label_reads == (["t1"] if broken == "tab_unlesbar" else [])


def test_fresh_quota_reached_resolves_a_tab_only_known_to_the_pane_list(world):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id=None, start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)

    assert la._detect_fresh_active_quota_reached(
        world.proc, float(FRESH_EPOCH), herdr=_FreshHerdr({"t1": "[abgelöst] Alt"})
    ) == []


def test_fresh_quota_reached_keeps_screen_errors_and_unreadable_screens_skipped(world):
    _add_agy_with_tab(world.proc, 6001, "w1:p1", tab_id="t1", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)
    _add_agy_with_tab(world.proc, 6002, "w1:p3", tab_id="t3", start_epoch=FRESH_EPOCH + 60, cwd=world.cwd)

    assert la._detect_fresh_active_quota_reached(
        world.proc, float(FRESH_EPOCH), herdr=_FreshHerdr({"t1": "bauer", "t3": "bauer"})
    ) == ["w1:p1"]
