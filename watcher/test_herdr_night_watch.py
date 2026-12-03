#!/usr/bin/env python3
"""Focused safety tests for the Herdr night watcher's decision function."""

from __future__ import annotations

import importlib.util
import csv
import json
import os
import tempfile
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone


SCRIPT = Path(__file__).with_name("herdr-night-watch.py")
SPEC = importlib.util.spec_from_file_location("herdr_night_watch", SCRIPT)
assert SPEC and SPEC.loader
WATCHER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WATCHER)
# Isolate unit tests from live headless agents running on the host machine.
_EMPTY_PROC_DIR = tempfile.TemporaryDirectory()
WATCHER.DEFAULT_PROC_ROOT = Path(_EMPTY_PROC_DIR.name)
os.environ.pop("HERDR_NIGHT_WATCH_PROC_ROOT", None)


def agent(pane_id: str, status: str | None) -> dict[str, object]:
    return {"pane_id": pane_id, "agent_status": status}


LIVE_STATE = {"demo": False, "monitoring_scope": "live_agents", "targets": []}


class LiveScopeEvaluationTests(unittest.TestCase):
    def evaluate(
        self, agents: list[dict[str, object]] | None = None, *, list_agents_side_effect=None
    ) -> tuple[str, list[str]]:
        list_agents_kwargs = (
            {"side_effect": list_agents_side_effect}
            if list_agents_side_effect is not None
            else {"return_value": agents}
        )
        with (
            patch.object(WATCHER, "verify_herdr"),
            patch.object(WATCHER, "list_agents", **list_agents_kwargs),
            patch.object(WATCHER.time, "sleep"),
        ):
            return WATCHER.evaluate(LIVE_STATE)

    def test_no_working_agents_is_terminal(self) -> None:
        result, statuses = self.evaluate([agent("p1", "idle"), agent("p2", "done")])
        self.assertEqual(result, "terminal")
        self.assertEqual(statuses, ["p1=idle", "p2=done"])

    def test_new_or_existing_work_keeps_the_run_active(self) -> None:
        result, statuses = self.evaluate([agent("p1", "idle"), agent("p-new", "working")])
        self.assertEqual(result, "active")
        self.assertEqual(statuses, ["p1=idle", "p-new=working"])

    def test_unknown_or_missing_status_refuses_shutdown_after_recheck(self) -> None:
        # The recheck window itself calls list_agents() again; keep returning
        # the same uncertain reading so the final refusal is still asserted.
        result, _ = self.evaluate(list_agents_side_effect=lambda: [agent("p1", "unknown")])
        self.assertEqual(result, "refuse")

        result, _ = self.evaluate(list_agents_side_effect=lambda: [agent("p1", None)])
        self.assertEqual(result, "refuse")

    def test_blocked_status_refuses_immediately_without_recheck(self) -> None:
        calls = {"count": 0}

        def list_agents_once():
            calls["count"] += 1
            return [agent("p1", "blocked")]

        result, _ = self.evaluate(list_agents_side_effect=list_agents_once)
        self.assertEqual(result, "refuse")
        # "blocked" is an explicit signal; it must not trigger the uncertain-
        # status recheck loop, which would call list_agents() again.
        self.assertEqual(calls["count"], 1)

    def test_unknown_status_recovers_after_a_brief_recheck(self) -> None:
        # First poll reports "unknown" for a momentarily transitioning pane;
        # the recheck poll finds it settled into "idle". The run must not be
        # refused for a reading that resolved within the grace window.
        responses = iter([[agent("p1", "unknown")], [agent("p1", "idle")]])
        result, statuses = self.evaluate(list_agents_side_effect=lambda: next(responses))
        self.assertEqual(result, "terminal")
        self.assertEqual(statuses, ["p1=idle"])


class CompletionActionTests(unittest.TestCase):
    def test_shutdown_forces_open_apps_closed_and_checks_windows_exit_code(self) -> None:
        with (
            patch.object(WATCHER, "powershell_executable", return_value="/usr/bin/powershell.exe"),
            patch.object(
                WATCHER.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stderr="", stdout=""),
            ) as run,
            patch.object(WATCHER, "log"),
        ):
            WATCHER.request_windows_shutdown_now()

        command = run.call_args.args[0]
        powershell_script = command[-1]
        self.assertIn("shutdown.exe /s /f /t 0", powershell_script)
        self.assertIn("if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }", powershell_script)
        self.assertFalse(any("shutdown.exe" in str(argument) for argument in command[:-1]))

    def test_shutdown_reports_windows_command_failure(self) -> None:
        with (
            patch.object(WATCHER, "powershell_executable", return_value="/usr/bin/powershell.exe"),
            patch.object(
                WATCHER.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=5, stderr="access denied", stdout=""),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "access denied"):
                WATCHER.request_windows_shutdown_now()

    def test_shutdown_refuses_when_powershell_cannot_be_resolved(self) -> None:
        with patch.object(WATCHER, "powershell_executable", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "powershell.exe is unavailable"):
                WATCHER.request_windows_shutdown_now()

    def test_unknown_settings_fail_closed_to_shutdown(self) -> None:
        self.assertEqual(WATCHER.completion_action("sleep"), "sleep")
        self.assertEqual(WATCHER.completion_action("shutdown"), "shutdown")
        self.assertEqual(WATCHER.completion_action("something else"), "shutdown")
        self.assertEqual(WATCHER.completion_action(["sleep"]), "shutdown")
        self.assertEqual(WATCHER.warning_seconds(10), 10)
        self.assertEqual(WATCHER.warning_seconds(9), 300)

    def test_sleep_warning_never_starts_a_windows_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, warning_path, root / "watch.log")),
                patch.object(WATCHER, "shutil") as shutil_mock,
                patch.object(WATCHER, "subprocess") as subprocess_mock,
            ):
                WATCHER.schedule_shutdown(
                    {
                        "run_id": "test-run",
                        "warning_seconds": 300,
                        "completion_action": "sleep",
                        "dry_run": False,
                    }
                )
            self.assertEqual(WATCHER.load_json(warning_path)["completion_action"], "sleep")
            shutil_mock.which.assert_not_called()
            subprocess_mock.run.assert_not_called()

    def test_warning_setting_preserves_the_completion_action(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock")),
                patch.object(WATCHER, "settings_path", return_value=root / "settings.json"),
            ):
                WATCHER.write_json(root / "settings.json", {"completion_action": "sleep"})
                WATCHER.set_warning_seconds(120)
            self.assertEqual(
                WATCHER.load_json(root / "settings.json"),
                {"completion_action": "sleep", "warning_seconds": 120},
            )


class WindowsInstallPathTests(unittest.TestCase):
    def test_drive_relative_windows_paths_are_rejected(self) -> None:
        self.assertIsNone(WATCHER.windows_path_to_wsl("C:logs"))
        self.assertEqual(WATCHER.windows_path_to_wsl(r"C:\logs"), Path("/mnt/c/logs"))
        self.assertEqual(WATCHER.windows_path_to_wsl("D:/logs"), Path("/mnt/d/logs"))

    def test_multiple_installations_require_a_matching_windows_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for username in ("zeta", "alpha"):
                (root / username / "Apps" / "HerdrNachtwaechter").mkdir(parents=True)
            real_path = WATCHER.Path

            def mapped_path(value: object) -> Path:
                return root if value == "/mnt/c/Users" else real_path(value)

            with (
                patch.object(WATCHER, "Path", side_effect=mapped_path),
                patch.dict(
                    WATCHER.os.environ,
                    {"USER": "unknown-profile", "HERDR_NIGHT_WATCH_LOG_DIR": ""},
                    clear=False,
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "Several HerdrNachtwaechter installations"):
                    WATCHER.default_windows_install_log_dir()

            with (
                patch.object(WATCHER, "Path", side_effect=mapped_path),
                patch.dict(
                    WATCHER.os.environ,
                    {"USER": "alpha", "HERDR_NIGHT_WATCH_LOG_DIR": ""},
                    clear=False,
                ),
            ):
                self.assertEqual(
                    WATCHER.default_windows_install_log_dir(),
                    root / "alpha" / "Apps" / "HerdrNachtwaechter" / "logs",
                )


class ArmingTests(unittest.TestCase):
    def test_explicit_start_accepts_no_current_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock")),
                patch.object(WATCHER, "settings_path", return_value=root / "settings.json"),
                patch.object(WATCHER, "verify_herdr"),
                patch.object(WATCHER, "list_agents", return_value=[]),
            ):
                WATCHER.arm(False, 1, 5, 300)
            self.assertEqual(WATCHER.load_json(state_path)["armed_working_count"], 0)

    def test_arm_serializes_state_and_warning_updates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            lock_held = False

            @contextmanager
            def tracked_completion_lock():
                nonlocal lock_held
                self.assertFalse(lock_held)
                lock_held = True
                try:
                    yield
                finally:
                    lock_held = False

            def verify_while_locked() -> None:
                self.assertTrue(lock_held)

            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "settings_path", return_value=root / "settings.json"),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
                patch.object(WATCHER, "reset_stale_run_after_restart"),
                patch.object(WATCHER, "completion_lock", side_effect=tracked_completion_lock),
                patch.object(WATCHER, "verify_herdr", side_effect=verify_while_locked),
                patch.object(WATCHER, "list_agents", return_value=[]),
                patch.object(WATCHER, "log"),
            ):
                WATCHER.arm(False, 1, 5, 300)

            self.assertFalse(lock_held)
            self.assertEqual(WATCHER.load_json(state_path)["boot_id"], "boot-current")


class ConfirmationTests(unittest.TestCase):
    def setUp(self) -> None:
        # Existing history/boot tests assume a successful fresh safety decision.
        self.fresh_decision = patch.object(WATCHER, "evaluate", return_value=("terminal", []))
        self.fresh_decision.start()
        self.addCleanup(self.fresh_decision.stop)

    def test_windows_boot_time_marker_parses_round_trip_timestamp(self) -> None:
        for suffix in ("Z", "+02:00", "-05:00", ""):
            parsed = WATCHER.windows_boot_time_from_marker(
                f"wsl:test|windows:2026-08-22T10:00:00.1234567{suffix}"
            )
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed.microsecond, 123456)
        self.assertEqual(
            WATCHER.windows_boot_time_from_marker(
                "wsl:test|windows:2026-08-22T10:00:00.1234567Z"
            ).tzinfo,
            timezone.utc,
        )
        self.assertIsNone(WATCHER.windows_boot_time_from_marker("wsl:test"))
        self.assertIsNone(
            WATCHER.windows_boot_time_from_marker("wsl:test|windows:not-a-time")
        )

    def test_cim_and_native_markers_describe_the_same_boot(self) -> None:
        cim_marker = "wsl:same-wsl|windows:2026-10-17T08:17:22.5000000Z"
        native_marker = "wsl:same-wsl|windows:2026-10-17T08:17:23.6294080Z"
        self.assertTrue(WATCHER.boot_markers_match(cim_marker, native_marker))
        self.assertTrue(WATCHER.boot_markers_match(native_marker, cim_marker))

    def test_identical_markers_match(self) -> None:
        marker = "wsl:same-wsl|windows:2026-10-17T08:17:22.5000000Z"
        self.assertTrue(WATCHER.boot_markers_match(marker, marker))

    def test_different_wsl_boot_means_different_session(self) -> None:
        previous = "wsl:first-wsl|windows:2026-10-17T08:17:22.5000000Z"
        current = "wsl:second-wsl|windows:2026-10-17T08:17:23.6294080Z"
        self.assertFalse(WATCHER.boot_markers_match(previous, current))

    def test_later_windows_boot_means_different_session(self) -> None:
        previous = "wsl:same-wsl|windows:2026-10-17T08:17:22.5000000Z"
        current = "wsl:same-wsl|windows:2026-10-17T10:17:22.5000000Z"
        self.assertFalse(WATCHER.boot_markers_match(previous, current))

    def test_unparsable_markers_cannot_be_compared(self) -> None:
        self.assertIsNone(WATCHER.boot_markers_match(None, "wsl:x|windows:2026-10-17T08:17:22.5000000Z"))
        self.assertIsNone(WATCHER.boot_markers_match("wsl:x|windows:2026-10-17T08:17:22.5000000Z", None))

    def test_status_channel_marker_does_not_reset_armed_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state_path.write_text(
                json.dumps(
                    {
                        "run_id": "run-1",
                        "boot_id": "wsl:same-wsl|windows:2026-10-17T08:17:22.5000000Z",
                        "armed_at": "2026-10-26T20:00:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "record_cancellation"),
                patch.object(WATCHER, "log"),
            ):
                reset = WATCHER.reset_stale_run_after_restart(
                    current_boot_id="wsl:same-wsl|windows:2026-10-17T08:17:23.6294080Z"
                )
            self.assertFalse(reset)
            state = WATCHER.load_json(state_path)
            self.assertNotIn("outcome", state)

    def test_real_windows_reboot_still_resets_armed_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state_path.write_text(
                json.dumps(
                    {
                        "run_id": "run-1",
                        "boot_id": "wsl:same-wsl|windows:2026-10-17T08:17:22.5000000Z",
                        "armed_at": "2026-10-26T20:00:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "record_cancellation"),
                patch.object(WATCHER, "log"),
            ):
                reset = WATCHER.reset_stale_run_after_restart(
                    current_boot_id="wsl:same-wsl|windows:2026-10-18T09:00:00.0000000Z"
                )
            self.assertTrue(reset)
            state = WATCHER.load_json(state_path)
            self.assertEqual(state.get("outcome"), "reset_after_restart")

    def test_boot_marker_wait_refuses_when_deadline_is_already_expired(self) -> None:
        with patch.object(WATCHER, "runtime_boot_id") as runtime_boot_id:
            with self.assertRaisesRegex(RuntimeError, "boot marker unavailable"):
                WATCHER.wait_for_runtime_boot_id(0)
        runtime_boot_id.assert_not_called()

    def test_confirmation_refreshes_boot_marker_before_loading_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            WATCHER.write_json(root / "active-run.json", {"run_id": "boot-run", "outcome": None})
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current") as wait,
                patch.object(WATCHER, "reset_stale_run_after_restart") as reset,
            ):
                with self.assertRaisesRegex(RuntimeError, "No matching Herdr completion warning"):
                    WATCHER.confirm_completion()
            wait.assert_called_once_with(WATCHER.CONFIRM_BOOT_MARKER_DEADLINE_SECONDS)
            reset.assert_called_once_with(force=True, current_boot_id="boot-current")

    def test_confirmation_boot_refresh_uses_remaining_warning_window(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            now = datetime(2026, 8, 23, 8, 0, tzinfo=timezone.utc)
            WATCHER.write_json(
                state_path,
                {
                    "run_id": "remaining-window-run",
                    "outcome": None,
                    "dry_run": True,
                    "completion_action": "shutdown",
                },
            )
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "remaining-window-run",
                    "completion_action": "shutdown",
                    "cancelable_until": (now + timedelta(seconds=3)).isoformat(),
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "utc_now", return_value=now),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current") as wait,
                patch.object(WATCHER, "reset_stale_run_after_restart") as reset,
            ):
                WATCHER.confirm_completion()
            wait.assert_called_once_with(3.0)
            reset.assert_called_once_with(force=True, current_boot_id="boot-current")

    def test_confirmation_boot_refresh_bounds_invalid_warning_time(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(warning_path, {"cancelable_until": 42})
            with patch.object(
                WATCHER,
                "paths",
                return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
            ):
                self.assertEqual(
                    WATCHER.confirmation_boot_marker_deadline_seconds(),
                    WATCHER.CONFIRM_BOOT_MARKER_DEADLINE_SECONDS,
                )

    def test_confirmation_does_not_wait_when_warning_window_is_expired(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            now = datetime(2026, 8, 23, 8, 0, tzinfo=timezone.utc)
            WATCHER.write_json(state_path, {"run_id": "expired-run", "outcome": None})
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "expired-run",
                    "completion_action": "shutdown",
                    "cancelable_until": (now - timedelta(seconds=1)).isoformat(),
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "utc_now", return_value=now),
                patch.object(WATCHER, "wait_for_runtime_boot_id") as wait,
            ):
                with self.assertRaisesRegex(RuntimeError, "warning is no longer active"):
                    WATCHER.confirm_completion()
            wait.assert_not_called()

    def test_confirmation_refuses_without_a_matching_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            WATCHER.write_json(state_path, {"run_id": "test-run", "outcome": None})
            with patch.object(
                WATCHER,
                "paths",
                return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
            ), patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"):
                with self.assertRaisesRegex(RuntimeError, "No matching Herdr completion warning"):
                    WATCHER.confirm_completion()

    def test_observation_confirmation_never_calls_windows_power_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(
                state_path,
                {
                    "run_id": "observe-run",
                    "outcome": None,
                    "dry_run": True,
                    "completion_action": "sleep",
                },
            )
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "observe-run",
                    "completion_action": "sleep",
                    "cancelable_until": (WATCHER.utc_now() + timedelta(seconds=60)).isoformat(),
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
                patch.object(WATCHER, "request_windows_sleep") as sleep,
                patch.object(WATCHER, "request_windows_shutdown_now") as shutdown,
            ):
                WATCHER.confirm_completion()
            sleep.assert_not_called()
            shutdown.assert_not_called()
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "dry_run_confirmed")

    def test_cancel_still_aborts_when_history_is_not_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, {"run_id": "cancel-run", "outcome": None})
            (root / "cancellation-history.csv").write_bytes(b"\xff\xfeinvalid")
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "reset_stale_run_after_restart") as reset,
                patch.object(WATCHER, "abort_shutdown_if_ours", return_value=True) as abort,
            ):
                before = WATCHER.time.monotonic()
                WATCHER.cancel("test")
            reset.assert_called_once()
            reset_kwargs = reset.call_args.kwargs
            self.assertTrue(reset_kwargs["force"])
            self.assertGreaterEqual(reset_kwargs["boot_marker_deadline"], before)
            self.assertLessEqual(
                reset_kwargs["boot_marker_deadline"],
                before + WATCHER.CANCEL_BOOT_MARKER_DEADLINE_SECONDS + 0.1,
            )
            abort.assert_called_once()
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "cancelled")


class ConnectivityTests(unittest.TestCase):
    def test_network_grace_requires_five_uninterrupted_minutes(self) -> None:
        self.assertFalse(WATCHER.network_grace_elapsed({"network_unavailable_since": None}))
        recent = (WATCHER.utc_now() - timedelta(seconds=299)).isoformat()
        self.assertFalse(WATCHER.network_grace_elapsed({"network_unavailable_since": recent}))
        elapsed = (WATCHER.utc_now() - timedelta(seconds=300)).isoformat()
        self.assertTrue(WATCHER.network_grace_elapsed({"network_unavailable_since": elapsed}))

    def test_connectivity_return_clears_the_grace_period(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state = {
                "run_id": "watch-run",
                "network_unavailable_since": WATCHER.iso_now(),
                "withdrawn_warning_id": "warning-1",
            }
            WATCHER.write_json(state_path, state)
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock")),
                patch.object(WATCHER, "internet_available", return_value=True),
            ):
                monitor = WATCHER.ConnectivityMonitor()
                self.assertTrue(monitor.refresh(state))
            self.assertIsNone(state["network_unavailable_since"])
            self.assertEqual(state["withdrawn_warning_id"], "warning-1")
            persisted = WATCHER.load_json(state_path)
            self.assertIsNone(persisted["network_unavailable_since"])
            self.assertEqual(persisted["withdrawn_warning_id"], "warning-1")


class CompletionHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        # Existing history/boot tests assume a successful fresh safety decision.
        self.fresh_decision = patch.object(WATCHER, "evaluate", return_value=("terminal", []))
        self.fresh_decision.start()
        self.addCleanup(self.fresh_decision.stop)
        original_log_dir = WATCHER.WINDOWS_INSTALL_LOG_DIR
        WATCHER.WINDOWS_INSTALL_LOG_DIR = None
        self.addCleanup(setattr, WATCHER, "WINDOWS_INSTALL_LOG_DIR", original_log_dir)

    def test_history_keeps_only_the_latest_thirty_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "log"),
            ):
                for index in range(31):
                    WATCHER.record_completion("sleep", "agents_finished", f"run-{index}")
            history = (root / "completion-history.csv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(history), 31)  # Header plus the latest 30 events.
            self.assertNotIn("run-0", "\n".join(history))
            self.assertIn("run-30", "\n".join(history))

    def test_cancellation_history_records_the_stop_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "log"),
            ):
                WATCHER.record_cancellation("live_window_moon", "run-test")
            history = (root / "cancellation-history.csv").read_text(encoding="utf-8")
            self.assertIn("live_window_moon", history)
            self.assertIn("run-test", history)

    def test_value_error_while_writing_history_aborts_with_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "log"),
                patch.object(csv.DictWriter, "writerows", side_effect=ValueError("bad row")),
            ):
                with self.assertRaisesRegex(RuntimeError, "Completion history could not be persisted"):
                    WATCHER.record_completion("shutdown", "agents_finished", "run-value-error")

    def test_confirmation_history_failure_removes_owned_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, {"run_id": "confirm-run", "outcome": None, "dry_run": False})
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "confirm-run",
                    "completion_action": "shutdown",
                    "cancelable_until": (WATCHER.utc_now() + timedelta(seconds=60)).isoformat(),
                },
            )
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, warning_path, root / "watch.lock")),
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
                patch.object(WATCHER, "reset_stale_run_after_restart"),
                patch.object(WATCHER, "record_completion", side_effect=RuntimeError("history unavailable")),
                patch.object(WATCHER, "powershell_executable", return_value="/usr/bin/powershell.exe"),
                patch.object(
                    WATCHER.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stderr="", stdout=""),
                ) as run,
                patch.object(WATCHER, "log"),
            ):
                with self.assertRaisesRegex(RuntimeError, "history unavailable"):
                    WATCHER.confirm_completion()
            self.assertFalse(warning_path.exists())
            run.assert_not_called()
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "shutdown_failed")

    def test_successful_shutdown_confirmation_persists_before_windows_request(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            state = {"run_id": "confirm-run", "outcome": None, "dry_run": False}
            WATCHER.write_json(state_path, state)
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "confirm-run",
                    "completion_action": "shutdown",
                    "cancelable_until": (WATCHER.utc_now() + timedelta(seconds=60)).isoformat(),
                },
            )
            operations: list[str] = []
            original_finish = WATCHER.finish

            def finish_and_record(current: dict[str, object], outcome: str, detail: str) -> None:
                operations.append("finish")
                original_finish(current, outcome, detail)

            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, warning_path, root / "watch.lock")),
                patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
                patch.object(WATCHER, "reset_stale_run_after_restart"),
                patch.object(
                    WATCHER,
                    "record_completion",
                    side_effect=lambda *_args: operations.append("record"),
                ),
                patch.object(WATCHER, "finish", side_effect=finish_and_record),
                patch.object(
                    WATCHER,
                    "request_windows_shutdown_now",
                    side_effect=lambda: operations.append("shutdown"),
                ),
                patch.object(WATCHER, "log"),
            ):
                self.assertEqual(WATCHER.confirm_completion(), 0)

            self.assertEqual(operations, ["record", "finish", "shutdown"])
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "shutdown_confirmed")
            self.assertFalse(warning_path.exists())


class ShutdownSchedulingTests(unittest.TestCase):
    def state(self) -> dict[str, object]:
        return {
            "run_id": "schedule-run",
            "warning_seconds": 300,
            "completion_action": "shutdown",
            "dry_run": False,
        }

    def test_reset_stale_run_clears_state_from_a_different_boot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, {"run_id": "restart-run", "boot_id": "old-boot"})
            WATCHER.write_json(warning_path, {"run_id": "restart-run"})
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, warning_path, root / "watch.lock")),
                patch.object(WATCHER, "record_cancellation"),
                patch.object(WATCHER, "log"),
            ):
                self.assertTrue(WATCHER.reset_stale_run_after_restart(current_boot_id="new-boot"))
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "reset_after_restart")
            self.assertFalse(warning_path.exists())

    def test_reset_stale_legacy_run_uses_windows_boot_time(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(
                state_path,
                {"run_id": "legacy-run", "armed_at": "2026-08-22T08:00:00+00:00"},
            )
            WATCHER.write_json(warning_path, {"run_id": "legacy-run"})
            with (
                patch.object(WATCHER, "paths", return_value=(root, state_path, warning_path, root / "watch.lock")),
                patch.object(WATCHER, "record_cancellation"),
                patch.object(WATCHER, "log"),
            ):
                self.assertTrue(
                    WATCHER.reset_stale_run_after_restart(
                        current_boot_id="wsl:test|windows:2026-08-22T10:00:00+00:00"
                    )
                )
            self.assertEqual(WATCHER.load_json(state_path)["reset_reason"], "legacy_state_after_reboot")

    def test_reset_stale_legacy_run_after_boot_time_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            state = {"run_id": "legacy-run", "armed_at": "2026-08-22T12:00:00+00:00"}
            WATCHER.write_json(state_path, state)
            WATCHER.write_json(warning_path, {"run_id": "legacy-run"})
            with patch.object(
                WATCHER,
                "paths",
                return_value=(root, state_path, warning_path, root / "watch.lock"),
            ):
                self.assertFalse(
                    WATCHER.reset_stale_run_after_restart(
                        current_boot_id="wsl:test|windows:2026-08-22T10:00:00+00:00"
                    )
                )
            self.assertEqual(WATCHER.load_json(state_path), state)
            self.assertTrue(warning_path.exists())

    def test_shutdown_warning_does_not_start_windows_countdown_early(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER, "powershell_executable", return_value="/usr/bin/powershell.exe"),
                patch.object(WATCHER.subprocess, "run") as run,
                patch.object(WATCHER, "log"),
            ):
                WATCHER.schedule_shutdown(self.state())

            run.assert_not_called()
            self.assertTrue(warning_path.exists())

    def test_shutdown_warning_does_not_write_completion_early(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "powershell_executable", return_value="/usr/bin/powershell.exe"),
                patch.object(WATCHER, "record_completion") as record_completion,
                patch.object(WATCHER.subprocess, "run") as run,
                patch.object(WATCHER, "log"),
            ):
                WATCHER.schedule_shutdown(self.state())

            record_completion.assert_not_called()
            run.assert_not_called()
            self.assertTrue(warning_path.exists())

    def test_missing_powershell_rejects_shutdown_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "powershell_executable", return_value=None),
                patch.object(WATCHER, "log"),
            ):
                with self.assertRaisesRegex(RuntimeError, "powershell.exe is unavailable"):
                    WATCHER.schedule_shutdown(self.state())
            self.assertFalse(warning_path.exists())

    def test_cancel_owned_warning_never_calls_windows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "schedule-run",
                    "completion_action": "shutdown",
                    "cancelable_until": (WATCHER.utc_now() + timedelta(seconds=60)).isoformat(),
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "WINDOWS_INSTALL_LOG_DIR", root),
                patch.object(WATCHER.subprocess, "run") as run,
                patch.object(WATCHER, "log"),
            ):
                self.assertTrue(WATCHER.abort_shutdown_if_ours())

            run.assert_not_called()
            self.assertFalse(warning_path.exists())

    def test_abort_without_owned_warning_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with patch.object(
                WATCHER,
                "paths",
                return_value=(root, root / "active-run.json", root / "shutdown-warning.json", root / "watch.lock"),
            ):
                self.assertIsNone(WATCHER.abort_shutdown_if_ours())

    def test_abort_malformed_owned_warning_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            warning_path.write_text("{broken", encoding="utf-8")
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "log") as log,
            ):
                self.assertFalse(WATCHER.abort_shutdown_if_ours())

            self.assertTrue(warning_path.exists())
            log.assert_called_once()

    def test_stale_run_does_not_remove_newer_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "new-run",
                    "completion_action": "shutdown",
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
                ),
                patch.object(WATCHER, "log"),
            ):
                self.assertIsNone(WATCHER.abort_shutdown_if_ours("old-run"))

            self.assertTrue(warning_path.exists())

    def test_abort_owned_warning_reports_unlink_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(
                warning_path,
                {
                    "run_id": "schedule-run",
                    "completion_action": "shutdown",
                },
            )
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", warning_path, root / "watch.lock"),
                ),
                patch.object(Path, "unlink", side_effect=PermissionError("denied")),
                patch.object(WATCHER, "log") as log,
            ):
                self.assertFalse(WATCHER.abort_shutdown_if_ours())

            self.assertTrue(warning_path.exists())
            log.assert_called_once()


class WatchWarningRecoveryTests(unittest.TestCase):
    def state(self) -> dict[str, object]:
        return {
            "run_id": "watch-run",
            "poll_seconds": 1,
            "warning_seconds": 1,
            "quiet_seconds": 0,
            "all_terminal_since": "2020-01-01T00:00:00+00:00",
            "completion_action": "shutdown",
            "dry_run": False,
        }

    def patches(self, root: Path, state_path: Path):
        connectivity = SimpleNamespace(refresh=lambda state: False)
        return (
            patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
            patch.object(WATCHER, "reset_stale_run_after_restart"),
            patch.object(
                WATCHER,
                "paths",
                return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
            ),
            patch.object(WATCHER, "completion_lock", return_value=nullcontext()),
            patch.object(WATCHER, "ConnectivityMonitor", return_value=connectivity),
            patch.object(WATCHER, "network_grace_elapsed", return_value=False),
            patch.object(WATCHER, "schedule_shutdown"),
            patch.object(WATCHER, "active_run", return_value=self.state()),
            patch.object(WATCHER.time, "sleep"),
            patch.object(WATCHER, "log"),
        )

    def test_successful_shutdown_records_and_finishes_before_windows_request(self) -> None:
        state = self.state()
        state["warning_seconds"] = 0
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 31, 22, 26, tzinfo=timezone.utc)
            operations: list[str] = []

            def schedule_warning(current: dict[str, object], reason: str) -> None:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "completion_action": "shutdown",
                        "reason": reason,
                        "cancelable_until": base.isoformat(),
                    },
                )

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", []), ("terminal", [])],
                    )
                )
                stack.enter_context(patch.object(WATCHER, "utc_now", return_value=base))
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "record_completion",
                        side_effect=lambda *_args: operations.append("record"),
                    )
                )
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "request_windows_shutdown_now",
                        side_effect=lambda: operations.append("shutdown"),
                    )
                )
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                stack.enter_context(
                    patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning)
                )
                stack.enter_context(patch.object(WATCHER, "active_run", return_value=state))
                self.assertEqual(WATCHER.watch(), 0)

            self.assertEqual(operations, ["record", "shutdown"])
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "shutdown_scheduled")
            self.assertFalse(warning_path.exists())

    def test_dry_run_completion_removes_owned_warning_without_windows_action(self) -> None:
        state = self.state()
        state["dry_run"] = True
        state["warning_seconds"] = 0
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 31, 22, 26, tzinfo=timezone.utc)

            def schedule_warning(current: dict[str, object], reason: str) -> None:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "completion_action": "shutdown",
                        "reason": reason,
                        "cancelable_until": base.isoformat(),
                    },
                )

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", []), ("terminal", [])],
                    )
                )
                stack.enter_context(patch.object(WATCHER, "utc_now", return_value=base))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                shutdown = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                stack.enter_context(
                    patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning)
                )
                stack.enter_context(patch.object(WATCHER, "active_run", return_value=state))
                self.assertEqual(WATCHER.watch(), 0)

            record.assert_not_called()
            shutdown.assert_not_called()
            self.assertFalse(warning_path.exists())

    def test_cancelled_before_execution_uses_the_known_run_id(self) -> None:
        state = self.state()
        state["warning_seconds"] = 0
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 31, 22, 26, tzinfo=timezone.utc)

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", [])],
                    )
                )
                stack.enter_context(patch.object(WATCHER, "utc_now", return_value=base))
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                stack.enter_context(
                    patch.object(WATCHER, "active_run", side_effect=[state, None])
                )
                abort = stack.enter_context(
                    patch.object(WATCHER, "abort_shutdown_if_ours", return_value=True)
                )
                self.assertEqual(WATCHER.watch(), 0)

            abort.assert_called_once_with("watch-run")

    def test_warning_abort_failure_fails_closed_without_completion_action(self) -> None:
        state = self.state()
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)
            with ExitStack() as stack:
                stack.enter_context(patch.object(WATCHER, "load_json", side_effect=[state, state]))
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", []), ("active", ["p=working"])],
                    )
                )
                abort = stack.enter_context(patch.object(WATCHER, "abort_shutdown_or_fail", return_value=False))
                execute = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "utc_now",
                        side_effect=[base, base, base, base + timedelta(seconds=2)],
                    )
                )
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 1)
            abort.assert_called_once()
            execute.assert_not_called()
            record.assert_not_called()

    def test_successful_warning_abort_resets_quiet_period_and_resumes_monitoring(self) -> None:
        state = self.state()
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "load_json",
                        side_effect=[state, state, {"run_id": "watch-run", "outcome": "cancelled"}],
                    )
                )
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", []), ("active", ["p=working"])],
                    )
                )
                abort = stack.enter_context(patch.object(WATCHER, "abort_shutdown_or_fail", return_value=True))
                execute = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "utc_now",
                        side_effect=[base, base, base, base + timedelta(seconds=2)],
                    )
                )
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 0)
            abort.assert_called_once()
            execute.assert_not_called()
            record.assert_not_called()
            self.assertIsNone(WATCHER.load_json(state_path)["all_terminal_since"])

    def test_warning_removed_before_abort_fails_closed_in_watch(self) -> None:
        state = self.state()
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            evaluations = 0

            def evaluate_and_remove_warning(_state: dict[str, object]) -> tuple[str, list[str]]:
                nonlocal evaluations
                evaluations += 1
                if evaluations == 3:
                    warning_path.unlink(missing_ok=True)
                    return "active", ["p=working"]
                return "terminal", []

            def schedule_warning(_state: dict[str, object], _reason: str) -> None:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": state["run_id"],
                        "completion_action": "shutdown",
                        "cancelable_until": (WATCHER.utc_now() + timedelta(seconds=60)).isoformat(),
                    },
                )

            with ExitStack() as stack:
                stack.enter_context(patch.object(WATCHER, "evaluate", side_effect=evaluate_and_remove_warning))
                stack.enter_context(patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning))
                stack.enter_context(patch.object(WATCHER, "abort_shutdown_if_ours", wraps=WATCHER.abort_shutdown_if_ours))
                stack.enter_context(patch.object(WATCHER, "abort_shutdown_or_fail", wraps=WATCHER.abort_shutdown_or_fail))
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 1)
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "shutdown_abort_failed")

    def test_sleep_failure_clears_owned_warning_before_reraising(self) -> None:
        state = self.state()
        state["completion_action"] = "sleep"
        state["warning_seconds"] = 0
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)

            def schedule_warning(current: dict[str, object], reason: str) -> None:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "completion_action": "sleep",
                        "cancelable_until": (base + timedelta(seconds=60)).isoformat(),
                    },
                )

            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "evaluate",
                        side_effect=[("terminal", []), ("terminal", []), ("terminal", [])],
                    )
                )
                stack.enter_context(
                    patch.object(
                        WATCHER,
                        "utc_now",
                        side_effect=[base, base, base, base, base],
                    )
                )
                stack.enter_context(
                    patch.object(WATCHER, "record_completion", side_effect=RuntimeError("history unavailable"))
                )
                sleep = stack.enter_context(patch.object(WATCHER, "request_windows_sleep"))
                abort = stack.enter_context(
                    patch.object(WATCHER, "abort_shutdown_if_ours", wraps=WATCHER.abort_shutdown_if_ours)
                )
                for context in self.patches(root, state_path):
                    stack.enter_context(context)
                stack.enter_context(patch.object(WATCHER, "active_run", return_value=state))
                stack.enter_context(patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning))
                with self.assertRaisesRegex(RuntimeError, "history unavailable"):
                    WATCHER.watch()
            sleep.assert_not_called()
            abort.assert_called_once()
            self.assertFalse(warning_path.exists())
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "sleep_failed")


class DiagnosticLogTests(unittest.TestCase):
    def test_diagnostics_are_machine_readable_and_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with patch.object(
                WATCHER,
                "paths",
                return_value=(root, root / "active-run.json", root / "shutdown-warning.json", root / "watch.lock"),
            ):
                for index in range(WATCHER.DIAGNOSTIC_HISTORY_LIMIT + 1):
                    WATCHER.record_diagnostic(f"STATUS event={index}", sequence=index)
            entries = [
                json.loads(line)
                for line in (root / "diagnostics.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(entries), WATCHER.DIAGNOSTIC_HISTORY_LIMIT)
            self.assertEqual(entries[0]["sequence"], 1)
            self.assertEqual(entries[-1]["sequence"], WATCHER.DIAGNOSTIC_HISTORY_LIMIT)
            self.assertEqual(entries[-1]["event"], "STATUS")


class WithdrawnWarningRecoveryTests(unittest.TestCase):
    """The race where a confirmation recheck withdraws a live warning."""

    def state(self) -> dict[str, object]:
        return {
            "run_id": "watch-run",
            "poll_seconds": 1,
            "warning_seconds": 1,
            "quiet_seconds": 0,
            "all_terminal_since": "2020-01-01T00:00:00+00:00",
            "completion_action": "shutdown",
            "dry_run": False,
        }

    def base_patches(self, root: Path, state_path: Path):
        connectivity = SimpleNamespace(refresh=lambda state: False)
        return (
            patch.object(WATCHER, "wait_for_runtime_boot_id", return_value="boot-current"),
            patch.object(WATCHER, "reset_stale_run_after_restart"),
            patch.object(
                WATCHER,
                "paths",
                return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
            ),
            patch.object(WATCHER, "ConnectivityMonitor", return_value=connectivity),
            patch.object(WATCHER, "network_grace_elapsed", return_value=False),
            patch.object(WATCHER.time, "sleep"),
            patch.object(WATCHER, "log"),
        )

    def test_refused_warning_withdrawn_by_a_recheck_resumes_monitoring(self) -> None:
        state = self.state()
        state["warning_seconds"] = 30
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)
            evaluations = 0

            def evaluate(_state: dict[str, object]) -> tuple[str, list[str]]:
                nonlocal evaluations
                evaluations += 1
                if evaluations == 3:
                    warning_path.unlink(missing_ok=True)
                    current = WATCHER.load_json(state_path)
                    assert current is not None
                    current["withdrawn_warning_id"] = "w-1"
                    current["all_terminal_since"] = None
                    WATCHER.write_json(state_path, current)
                    return "refuse", ["p=blocked"]
                if evaluations == 4:
                    current = WATCHER.load_json(state_path)
                    assert current is not None
                    current["outcome"] = "cancelled"
                    WATCHER.write_json(state_path, current)
                    return "active", []
                return "terminal", []

            def schedule_warning(current: dict[str, object], _reason: str) -> str:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "warning_id": "w-1",
                        "completion_action": "shutdown",
                        "cancelable_until": (base + timedelta(seconds=60)).isoformat(),
                    },
                )
                return "w-1"

            with ExitStack() as stack:
                stack.enter_context(patch.object(WATCHER, "evaluate", side_effect=evaluate))
                stack.enter_context(patch.object(WATCHER, "utc_now", return_value=base))
                stack.enter_context(patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                shutdown = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                sleep_action = stack.enter_context(patch.object(WATCHER, "request_windows_sleep"))
                for context in self.base_patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 0)
            record.assert_not_called()
            shutdown.assert_not_called()
            sleep_action.assert_not_called()
            self.assertFalse(warning_path.exists())
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "cancelled")

    def test_final_action_is_skipped_when_the_warning_was_withdrawn(self) -> None:
        state = self.state()
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)
            clock: list[int] = []
            evaluations = 0

            def now() -> datetime:
                clock.append(len(clock))
                if len(clock) == 4:
                    # The second warning-window check races with the
                    # confirmation recheck: withdraw the warning right here.
                    warning_path.unlink(missing_ok=True)
                    current = WATCHER.load_json(state_path)
                    assert current is not None
                    current["withdrawn_warning_id"] = "w-1"
                    current["all_terminal_since"] = None
                    WATCHER.write_json(state_path, current)
                    return base + timedelta(seconds=2)
                return base

            def evaluate(_state: dict[str, object]) -> tuple[str, list[str]]:
                nonlocal evaluations
                evaluations += 1
                if evaluations == 4:
                    current = WATCHER.load_json(state_path)
                    assert current is not None
                    current["outcome"] = "cancelled"
                    WATCHER.write_json(state_path, current)
                    return "active", []
                return "terminal", []

            def schedule_warning(current: dict[str, object], _reason: str) -> str:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "warning_id": "w-1",
                        "completion_action": "shutdown",
                        "cancelable_until": (base + timedelta(seconds=60)).isoformat(),
                    },
                )
                return "w-1"

            with ExitStack() as stack:
                stack.enter_context(patch.object(WATCHER, "evaluate", side_effect=evaluate))
                stack.enter_context(patch.object(WATCHER, "utc_now", side_effect=now))
                stack.enter_context(patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                shutdown = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                sleep_action = stack.enter_context(patch.object(WATCHER, "request_windows_sleep"))
                for context in self.base_patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 0)
            record.assert_not_called()
            shutdown.assert_not_called()
            sleep_action.assert_not_called()
            self.assertFalse(warning_path.exists())
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "cancelled")

    def test_abort_or_fail_resumes_when_the_warning_was_withdrawn(self) -> None:
        state = {"run_id": "watch-run", "all_terminal_since": "2020-01-01T00:00:00+00:00"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(WATCHER, "abort_shutdown_if_ours", return_value=None))
            stack.enter_context(
                patch.object(
                    WATCHER,
                    "active_run",
                    return_value={"run_id": "watch-run", "withdrawn_warning_id": "w-1", "all_terminal_since": None},
                )
            )
            finish = stack.enter_context(patch.object(WATCHER, "finish"))
            self.assertTrue(
                WATCHER.abort_shutdown_or_fail(
                    state,
                    "Herdr refused completion and the Windows shutdown warning could not be cancelled",
                    require_warning=True,
                    warning_identifier="w-1",
                )
            )
        finish.assert_not_called()
        self.assertEqual(state["withdrawn_warning_id"], "w-1")
        self.assertIsNone(state["all_terminal_since"])

    def test_abort_or_fail_without_the_marker_fails_closed(self) -> None:
        state = {"run_id": "watch-run"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(WATCHER, "abort_shutdown_if_ours", return_value=None))
            stack.enter_context(
                patch.object(WATCHER, "active_run", return_value={"run_id": "watch-run"})
            )
            finish = stack.enter_context(patch.object(WATCHER, "finish"))
            self.assertFalse(
                WATCHER.abort_shutdown_or_fail(
                    state,
                    "The active completion warning could not be removed",
                    require_warning=True,
                    warning_identifier="w-1",
                )
            )
        finish.assert_called_once()

    def test_completion_lock_is_reentrant_and_released(self) -> None:
        import fcntl

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            lock_path = root / "completion.lock"
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, root / "active-run.json", root / "shutdown-warning.json", root / "watch.lock"),
                ),
                WATCHER.completion_lock(),
            ):
                self.assertEqual(WATCHER._COMPLETION_LOCK_DEPTH, 1)
                with lock_path.open("r") as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with WATCHER.completion_lock():
                    self.assertEqual(WATCHER._COMPLETION_LOCK_DEPTH, 2)
                self.assertEqual(WATCHER._COMPLETION_LOCK_DEPTH, 1)
            self.assertEqual(WATCHER._COMPLETION_LOCK_DEPTH, 0)
            with lock_path.open("r") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)

    def test_run_command_times_out_in_the_default_path(self) -> None:
        self.assertIsNone(WATCHER._STATUS_DEADLINE)
        with patch.object(WATCHER, "WATCHER_COMMAND_TIMEOUT_SECONDS", 0.3):
            with self.assertRaisesRegex(RuntimeError, r"timed out after 0\.3s"):
                WATCHER.run_command(["sleep", "5"])
        self.assertEqual(WATCHER.run_command(["printf", "ok"]), "ok")

    def test_completed_detail_extracts_partial_output(self) -> None:
        import subprocess

        with_bytes = subprocess.TimeoutExpired(cmd=["herdr", "status"], timeout=60, output=b"partial")
        self.assertEqual(WATCHER.completed_detail(with_bytes, ["herdr", "status"]), "partial")
        with_text = subprocess.TimeoutExpired(cmd=["herdr", "status"], timeout=60, stderr="late failure")
        self.assertEqual(WATCHER.completed_detail(with_text, ["herdr", "status"]), "late failure")
        empty = subprocess.TimeoutExpired(cmd=["herdr", "status"], timeout=60)
        self.assertEqual(WATCHER.completed_detail(empty, ["herdr", "status"]), "no output from herdr status")

    def test_refresh_offline_transition_persists_the_new_field(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state = {"run_id": "watch-run", "network_unavailable_since": None}
            WATCHER.write_json(state_path, state)
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "internet_available", return_value=False),
            ):
                monitor = WATCHER.ConnectivityMonitor()
                self.assertFalse(monitor.refresh(state))
            self.assertIsNotNone(state["network_unavailable_since"])
            persisted = WATCHER.load_json(state_path)
            assert persisted is not None
            self.assertIsNotNone(persisted["network_unavailable_since"])

    def test_refresh_syncs_a_reconciled_state_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state = {"run_id": "watch-run", "network_unavailable_since": WATCHER.iso_now()}
            WATCHER.write_json(state_path, {"run_id": "watch-run", "network_unavailable_since": None})
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "internet_available", return_value=True),
                patch.object(WATCHER, "write_json") as write,
            ):
                monitor = WATCHER.ConnectivityMonitor()
                self.assertTrue(monitor.refresh(state))
            write.assert_not_called()
            self.assertIsNone(state["network_unavailable_since"])

    def test_refresh_without_a_transition_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state = {"run_id": "watch-run", "network_unavailable_since": None}
            WATCHER.write_json(state_path, state)
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "internet_available", return_value=True),
                patch.object(WATCHER, "write_json") as write,
            ):
                monitor = WATCHER.ConnectivityMonitor()
                self.assertTrue(monitor.refresh(state))
            write.assert_not_called()
            self.assertIsNone(state["network_unavailable_since"])

    def test_refresh_never_touches_a_state_from_a_different_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            state = {"run_id": "watch-run", "network_unavailable_since": WATCHER.iso_now()}
            WATCHER.write_json(state_path, {"run_id": "replaced-run", "network_unavailable_since": None})
            with (
                patch.object(
                    WATCHER,
                    "paths",
                    return_value=(root, state_path, root / "shutdown-warning.json", root / "watch.lock"),
                ),
                patch.object(WATCHER, "internet_available", return_value=True),
                patch.object(WATCHER, "write_json") as write,
            ):
                monitor = WATCHER.ConnectivityMonitor()
                self.assertTrue(monitor.refresh(state))
            write.assert_not_called()
            persisted = WATCHER.load_json(state_path)
            assert persisted is not None
            self.assertEqual(persisted["run_id"], "replaced-run")
            self.assertIsNone(persisted["network_unavailable_since"])

    def test_refuse_without_withdrawal_finishes_the_run(self) -> None:
        state = self.state()
        state["warning_seconds"] = 30
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "active-run.json"
            warning_path = root / "shutdown-warning.json"
            WATCHER.write_json(state_path, state)
            base = datetime(2026, 8, 23, tzinfo=timezone.utc)
            evaluations = 0

            def evaluate(_state: dict[str, object]) -> tuple[str, list[str]]:
                nonlocal evaluations
                evaluations += 1
                if evaluations == 3:
                    return "refuse", ["p=blocked"]
                return "terminal", []

            def schedule_warning(current: dict[str, object], _reason: str) -> str:
                WATCHER.write_json(
                    warning_path,
                    {
                        "run_id": current["run_id"],
                        "warning_id": "w-1",
                        "completion_action": "shutdown",
                        "cancelable_until": (base + timedelta(seconds=60)).isoformat(),
                    },
                )
                return "w-1"

            with ExitStack() as stack:
                stack.enter_context(patch.object(WATCHER, "evaluate", side_effect=evaluate))
                stack.enter_context(patch.object(WATCHER, "utc_now", return_value=base))
                stack.enter_context(patch.object(WATCHER, "schedule_shutdown", side_effect=schedule_warning))
                record = stack.enter_context(patch.object(WATCHER, "record_completion"))
                shutdown = stack.enter_context(patch.object(WATCHER, "request_windows_shutdown_now"))
                sleep_action = stack.enter_context(patch.object(WATCHER, "request_windows_sleep"))
                for context in self.base_patches(root, state_path):
                    stack.enter_context(context)
                self.assertEqual(WATCHER.watch(), 0)
            record.assert_not_called()
            shutdown.assert_not_called()
            sleep_action.assert_not_called()
            self.assertFalse(warning_path.exists())
            self.assertEqual(WATCHER.load_json(state_path)["outcome"], "refused")



WORKSPACES = [
    {"workspace_id": "wR", "label": "📐 Nightwatcher"},
    {"workspace_id": "wT", "label": "├─ Bau"},
    {"workspace_id": "wT2", "label": "╰─ Kinder"},
    {"workspace_id": "wD", "label": "🎨 design studio"},
    {"workspace_id": "wV", "label": "🏛️ vermarktung"},
]
TABS = [
    {"tab_id": "tA", "workspace_id": "wR", "label": "📐 architekt"},
    {"tab_id": "tE", "workspace_id": "wV", "label": "🔥 eskalations-architekt"},
    {"tab_id": "tC1", "workspace_id": "wR", "label": "⚡ C1 · Bridge"},
    {"tab_id": "tB", "workspace_id": "wT", "label": "🔨 bauer"},
    {"tab_id": "tC2", "workspace_id": "wR", "label": "⚡ C2 · Übergabe Sonnet"},
    {"tab_id": "tZ", "workspace_id": "wT2", "label": "zweitmeinung"},
    {"tab_id": "tDS", "workspace_id": "wD", "label": "design studio"},
    {"tab_id": "tArch2", "workspace_id": "wR", "label": "architekt-2"},
    {"tab_id": "tBS", "workspace_id": "wR", "label": "bauer-2"},
]


def live_like_agents():
    sub = {"subordinate_worker": "1", "supervisor_pane_id": "w1:p1"}
    return [
        {"pane_id": "a1", "tab_id": "tA", "workspace_id": "wR", "agent_status": "done", "completion_seq": 10},
        {"pane_id": "a2", "tab_id": "tE", "workspace_id": "wV", "agent_status": "blocked", "completion_seq": 5},
        {"pane_id": "a3", "tab_id": "tC1", "workspace_id": "wR", "agent_status": "done", "completion_seq": 7},
        {"pane_id": "a4", "tab_id": "tB", "workspace_id": "wT", "agent_status": "done", "completion_seq": 9, "tokens": sub},
        {"pane_id": "a5", "tab_id": "tC2", "workspace_id": "wR", "agent_status": "done", "completion_seq": 3},
        {"pane_id": "a6", "tab_id": "tZ", "workspace_id": "wT2", "agent_status": "blocked", "completion_seq": 4},
        {"pane_id": "a7", "tab_id": "tDS", "workspace_id": "wD", "agent_status": "done", "completion_seq": 12},
        {"pane_id": "a8", "tab_id": "tArch2", "workspace_id": "wR", "agent_status": "done", "completion_seq": 11, "tokens": sub},
        {"pane_id": "a9", "tab_id": "tBS", "workspace_id": "wR", "agent_status": "unknown", "completion_seq": 2, "tokens": sub},
        {"pane_id": "a10", "tab_id": "tX", "workspace_id": "wGONE", "agent_status": "done", "completion_seq": 20},
        {"pane_id": "a11", "tab_id": "tGONE", "workspace_id": "wR", "agent_status": "done", "completion_seq": 1},
        {"pane_id": "a12", "tab_id": "tA", "workspace_id": "wR", "agent_status": "idle", "completion_seq": 0},
    ]


def snapshot_payload(agents, tabs=TABS, workspaces=WORKSPACES):
    return {"id": "cli:api:snapshot", "result": {"snapshot": {"agents": agents, "tabs": tabs, "workspaces": workspaces}}}


class AttentionSummaryTests(unittest.TestCase):
    def setUp(self):
        # Die Tests füttern run_json direkt; die CLI-Auflösung darf keine installierte Herdr voraussetzen.
        patcher = patch.object(WATCHER, "herdr_executable", return_value="/usr/bin/herdr")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_normalize_label_strips_leading_emoji_variation_zwj_nbsp_and_casefolds(self):
        self.assertEqual(WATCHER.normalize_label("⚡ C3 · haltebereich-hauptbaum"), "c3 · haltebereich-hauptbaum")
        self.assertEqual(WATCHER.normalize_label("🔥 eskalations-architekt"), "eskalations-architekt")
        self.assertEqual(WATCHER.normalize_label("\U0001F3DB\uFE0F\u200D\u00A0Architekt"), "architekt")
        self.assertEqual(WATCHER.normalize_label("  bauer-2 "), "bauer-2")

    def test_live_like_fixture_yields_the_expected_split(self):
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(live_like_agents())), \
                patch.object(WATCHER, "list_agents", side_effect=AssertionError("kein zweiter Aufruf")):
            summary = WATCHER.live_agent_summary()

        self.assertTrue(summary["attention_available"])
        self.assertEqual((summary["total"], summary["done"], summary["blocked"], summary["unknown"], summary["idle"]),
                         (12, 8, 2, 1, 1))
        # Klasse A: Chef-Tabs, C1, Root-Chef mit Subordinate-Token (Vorrang), unbekannte IDs, design studio.
        self.assertEqual(summary["attention_done"], 6)
        self.assertEqual(summary["attention_blocked"], 1)
        self.assertEqual(summary["attention_total"], 7)
        # Klasse B: Baum-Präfix (bauer), Root-Worker-Tab (C2 / zweitmeinung im Baum), blockierter Zuarbeiter.
        self.assertEqual(summary["suppressed_done"], 2)
        self.assertEqual(summary["suppressed_blocked"], 1)
        self.assertEqual(summary["suppressed_unknown"], 1)

    def test_attention_items_list_blocked_first_then_done_by_completion_seq(self):
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(live_like_agents())):
            items = WATCHER.live_agent_summary()["attention_items"]

        self.assertEqual([item["status"] for item in items], ["blocked", "done", "done", "done", "done", "done", "done"])
        self.assertEqual(items[0]["tab"], "🔥 eskalations-architekt")
        done_tabs = [item["tab"] for item in items[1:]]
        self.assertEqual(done_tabs, ["", "design studio", "architekt-2", "📐 architekt", "⚡ C1 · Bridge", ""])

    def test_attention_items_are_capped_at_eight(self):
        many = [
            {"pane_id": f"x{i}", "tab_id": "tA", "workspace_id": "wR", "agent_status": "done", "completion_seq": i}
            for i in range(12)
        ]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(many)):
            summary = WATCHER.live_agent_summary()

        self.assertEqual(summary["attention_done"], 12)
        self.assertEqual(len(summary["attention_items"]), 8)  # fester Wert: die Grenze darf nicht mit dem Code mitwandern
        self.assertEqual(summary["attention_items"][0]["status"], "done")

    def test_list_valued_tab_id_falls_back_instead_of_crashing_the_summary(self):
        bad = [{"pane_id": "b1", "tab_id": ["t"], "workspace_id": "wR", "agent_status": "done", "completion_seq": 1}]
        legacy = [{"pane_id": "p1", "agent_status": "done"}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(bad)), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()

        self.assertFalse(summary["attention_available"])
        self.assertEqual(summary["done"], 1)

    def _ws_with_status(self, status_by_id):
        return [dict(ws, agent_status=status_by_id.get(ws["workspace_id"])) if ws["workspace_id"] in status_by_id
                else dict(ws) for ws in WORKSPACES]

    def test_done_tab_in_a_working_workspace_is_not_counted_for_you(self):
        """Orangener Workspace-Punkt in Herdr (arbeitender Tab): der fertige Chef-Tab zählt nicht als blau."""
        agents = [{"pane_id": "a1", "tab_id": "tA", "workspace_id": "wR", "agent_status": "done", "completion_seq": 5}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(agents, workspaces=self._ws_with_status({"wR": "working"}))):
            summary = WATCHER.live_agent_summary()

        self.assertEqual(summary["done"], 1)  # roher Zähler bleibt unverändert
        self.assertEqual(summary["attention_done"], 0)
        self.assertEqual(summary["suppressed_done"], 1)
        self.assertEqual(summary["attention_items"], [])

    def test_blue_workspace_counts_once_with_its_newest_done_tab(self):
        """Blauer Workspace-Punkt in Herdr: genau 1 in "Für dich", der neueste fertige Tab ist der Eintrag."""
        agents = [
            {"pane_id": "a1", "tab_id": "tA", "workspace_id": "wR", "agent_status": "done", "completion_seq": 5},
            {"pane_id": "a2", "tab_id": "tArch2", "workspace_id": "wR", "agent_status": "done", "completion_seq": 9},
        ]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(agents, workspaces=self._ws_with_status({"wR": "done"}))):
            summary = WATCHER.live_agent_summary()

        self.assertEqual(summary["attention_done"], 1)
        self.assertEqual(summary["suppressed_done"], 1)
        self.assertEqual(len(summary["attention_items"]), 1)
        self.assertEqual(summary["attention_items"][0]["tab"], "architekt-2")

    def test_blocked_chef_tab_is_counted_even_in_a_working_workspace(self):
        agents = [{"pane_id": "a1", "tab_id": "tA", "workspace_id": "wR", "agent_status": "blocked", "completion_seq": 3}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(agents, workspaces=self._ws_with_status({"wR": "working"}))):
            summary = WATCHER.live_agent_summary()

        self.assertEqual(summary["attention_blocked"], 1)
        self.assertEqual(summary["attention_items"][0]["status"], "blocked")

    def test_invalid_workspace_agent_status_falls_back(self):
        legacy = [{"pane_id": "p1", "agent_status": "done"}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload([], workspaces=self._ws_with_status({"wR": 123}))), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()

        self.assertFalse(summary["attention_available"])
        self.assertNotIn("attention_done", summary)

    def test_malformed_completion_seq_falls_back_instead_of_crashing_the_summary(self):
        bad = [{"pane_id": "b1", "tab_id": "tA", "workspace_id": "wR", "agent_status": "done", "completion_seq": "12"}]
        legacy = [{"pane_id": "p1", "agent_status": "done"}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(bad)), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()

        self.assertFalse(summary["attention_available"])
        self.assertEqual(summary["done"], 1)
        self.assertNotIn("attention_items", summary)

    def test_failing_snapshot_falls_back_to_agent_list_with_attention_unavailable(self):
        legacy = [{"pane_id": "p1", "agent_status": "done"}, {"pane_id": "p2", "agent_status": "blocked"}]
        with patch.object(WATCHER, "run_json", side_effect=RuntimeError("snapshot kaputt")), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()

        self.assertFalse(summary["attention_available"])
        self.assertEqual((summary["total"], summary["done"], summary["blocked"]), (2, 1, 1))
        self.assertNotIn("attention_done", summary)
        self.assertNotIn("attention_items", summary)

    def test_partial_snapshot_without_tabs_never_treats_everything_as_attention(self):
        broken = {"id": "x", "result": {"snapshot": {"agents": live_like_agents(), "workspaces": WORKSPACES}}}
        legacy = [{"pane_id": "p1", "agent_status": "done"}]
        with patch.object(WATCHER, "run_json", return_value=broken), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()

        self.assertFalse(summary["attention_available"])
        self.assertEqual(summary["done"], 1)
        self.assertNotIn("attention_done", summary)

    def test_non_dict_payload_falls_back(self):
        with patch.object(WATCHER, "run_json", return_value=["kein", "objekt"]), \
                patch.object(WATCHER, "list_agents", return_value=[]):
            summary = WATCHER.live_agent_summary()
        self.assertFalse(summary["attention_available"])

    def test_snapshot_is_one_read_only_call(self):
        calls = []

        def fake_run_json(arguments):
            calls.append(arguments)
            return snapshot_payload([])

        with patch.object(WATCHER, "run_json", side_effect=fake_run_json):
            WATCHER.live_agent_summary()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2:], ["api", "snapshot"])


def _team_ws(ws_id, label, number=None):
    ws = {"workspace_id": ws_id, "label": label}
    if number is not None:
        ws["number"] = number
    return ws


def _team_agent(pane_id, tab_id, ws_id, status, seq=1, tokens=None):
    agent_entry = {"pane_id": pane_id, "tab_id": tab_id, "workspace_id": ws_id, "agent_status": status,
                   "completion_seq": seq}
    if tokens is not None:
        agent_entry["tokens"] = tokens
    return agent_entry


TEAM_TABS = [
    {"tab_id": "tArch", "workspace_id": "wArch", "label": "📐 architekt"},
    {"tab_id": "tArch2", "workspace_id": "wArch", "label": "architekt-2"},
    {"tab_id": "tBau", "workspace_id": "wBau", "label": "🔨 bauer"},
    {"tab_id": "tMid", "workspace_id": "wMid", "label": "zwischenstation"},
    {"tab_id": "tFlat", "workspace_id": "wFlat", "label": "rechercheur"},
    {"tab_id": "tB", "workspace_id": "wB", "label": "📐 architekt"},
    {"tab_id": "tBBau", "workspace_id": "wBBau", "label": "🔨 bauer"},
]


def _team_workspaces(**status_by_id):
    """Zwei Team-Cluster: wArch mit Kind wBau, wB mit Kind wBBau; plus Einzel-Workspaces wMid und wFlat."""
    workspaces = [
        _team_ws("wArch", "📐 architekt-team", 1),
        _team_ws("wBau", "├─ 🔨 Bau", 2),
        _team_ws("wMid", "🏛️ mittler", 3),
        _team_ws("wFlat", "🧰 ad-hoc", 4),
        _team_ws("wB", "📐 renderer-v4-1", 5),
        _team_ws("wBBau", "╰─ 🔨 Bau", 6),
    ]
    for ws in workspaces:
        if ws["workspace_id"] in status_by_id:
            ws["agent_status"] = status_by_id[ws["workspace_id"]]
    return workspaces


class TeamClusterAttentionTests(unittest.TestCase):
    """Team-Cluster-Wahrheit: fertige Teamleads zählen nicht, solange ihr Team (Tabs, Kinder, Worker) arbeitet."""

    def setUp(self):
        patcher = patch.object(WATCHER, "herdr_executable", return_value="/usr/bin/herdr")
        patcher.start()
        self.addCleanup(patcher.stop)

    def summary(self, agents, workspaces):
        return WATCHER.build_attention_summary(agents, TEAM_TABS, workspaces)

    def test_t1_done_teamlead_with_working_child_workspace_is_suppressed(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "working")]
        summary = self.summary(agents, _team_workspaces(wArch="done", wBau="working"))
        self.assertEqual(summary["attention_done"], 0)
        self.assertEqual(summary["suppressed_done"], 1)

    def test_t2_done_teamlead_with_working_tab_in_same_workspace_is_suppressed(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wArch:p2", "tArch2", "wArch", "working")]
        summary = self.summary(agents, _team_workspaces(wArch="done"))
        self.assertEqual(summary["attention_done"], 0)
        self.assertEqual(summary["suppressed_done"], 1)

    def test_t3_done_child_workspace_with_working_tab_still_suppresses_the_teamlead(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "working")]
        summary = self.summary(agents, _team_workspaces(wArch="done", wBau="done"))
        self.assertEqual(summary["attention_done"], 0)
        self.assertEqual(summary["suppressed_done"], 1)

    def test_t4_transitive_supervisor_chain_of_a_flat_worker_suppresses_the_root_teamlead(self):
        agents = [
            _team_agent("wArch:p1", "tArch", "wArch", "done", 5),
            _team_agent("wMid:p1", "tMid", "wMid", "idle", tokens={"supervisor_pane_id": "wArch:p1"}),
            _team_agent("wFlat:p1", "tFlat", "wFlat", "working", tokens={"supervisor_pane_id": "wMid:p1"}),
        ]
        summary = self.summary(agents, _team_workspaces(wArch="done", wFlat="working"))
        self.assertEqual(summary["attention_done"], 0)
        self.assertEqual(summary["suppressed_done"], 1)

    def test_t5_done_teamlead_with_idle_cluster_is_counted_exactly_once(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "idle")]
        summary = self.summary(agents, _team_workspaces(wArch="done", wBau="idle"))
        self.assertEqual(summary["attention_done"], 1)
        self.assertEqual(summary["suppressed_done"], 0)
        self.assertEqual(len(summary["attention_items"]), 1)

    def test_t6_blocked_teamlead_is_never_hidden_by_working_team_members(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "blocked", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "working")]
        summary = self.summary(agents, _team_workspaces(wArch="done", wBau="working"))
        self.assertEqual(summary["attention_blocked"], 1)
        self.assertEqual(summary["attention_items"][0]["status"], "blocked")

    def test_t7_cluster_roots_follow_number_not_list_position(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "working")]
        reversed_workspaces = list(reversed(_team_workspaces(wArch="done", wBau="working")))
        self.assertEqual(WATCHER._build_workspace_cluster_roots(reversed_workspaces)["wBau"], "wArch")
        self.assertEqual(self.summary(agents, reversed_workspaces)["attention_done"], 0)

        without_number = [_team_ws("wArch", "📐 architekt-team"), _team_ws("wBau", "├─ 🔨 Bau")]
        self.assertEqual(WATCHER._build_workspace_cluster_roots(without_number)["wBau"], "wArch")

    def test_t7_malformed_workspace_number_triggers_the_validation_fallback(self):
        for bad_number in (True, "2", 2.0):
            with self.subTest(number=bad_number), self.assertRaises(RuntimeError):
                WATCHER._validate_snapshot_field_types([], [], [_team_ws("wArch", "📐 x", bad_number)])
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload([], tabs=TEAM_TABS,
                                                                             workspaces=[_team_ws("wArch", "x", True)])), \
                patch.object(WATCHER, "list_agents", return_value=[]):
            self.assertFalse(WATCHER.live_agent_summary()["attention_available"])

    def test_t8_work_in_one_cluster_never_suppresses_a_finished_other_cluster(self):
        agents = [_team_agent("wArch:p1", "tArch", "wArch", "done", 5),
                  _team_agent("wBau:p1", "tBau", "wBau", "working"),
                  _team_agent("wB:p1", "tB", "wB", "done", 9),
                  _team_agent("wBBau:p1", "tBBau", "wBBau", "idle")]
        summary = self.summary(agents, _team_workspaces(wArch="done", wBau="working", wB="done", wBBau="idle"))
        self.assertEqual(summary["attention_done"], 1)
        self.assertEqual(summary["attention_items"][0]["workspace"], "📐 renderer-v4-1")

    def test_t9_malformed_pane_id_falls_back_instead_of_crashing(self):
        bad = [_team_agent(["wArch:p1"], "tArch", "wArch", "done", 5)]
        legacy = [{"pane_id": "p1", "agent_status": "done"}]
        with patch.object(WATCHER, "run_json", return_value=snapshot_payload(bad, tabs=TEAM_TABS,
                                                                             workspaces=_team_workspaces())), \
                patch.object(WATCHER, "list_agents", return_value=legacy):
            summary = WATCHER.live_agent_summary()
        self.assertFalse(summary["attention_available"])
        self.assertEqual(summary["done"], 1)

    def test_t10_malformed_tokens_and_missing_workspace_id_do_not_crash(self):
        agents = [
            _team_agent("wArch:p1", "tArch", "wArch", "done", 5),
            _team_agent("wFlat:p1", "tFlat", "wFlat", "working", tokens={"supervisor_pane_id": ["x"]}),
            _team_agent("wFlat:p2", "tFlat", "wFlat", "working", tokens={"supervisor_pane_id": 7}),
            _team_agent("wFlat:p3", "tFlat", "wFlat", "working", tokens="kaputt"),
        ]
        workspaces = _team_workspaces(wArch="done", wFlat="working") + [{"label": "├─ Waise", "agent_status": "working"}]
        summary = self.summary(agents, workspaces)
        self.assertEqual(summary["attention_done"], 1)
        self.assertEqual(set(summary), {
            "available", "total", "working", "background_working", "idle", "done", "blocked", "unknown",
            "attention_available", "attention_done", "attention_blocked", "attention_total",
            "suppressed_done", "suppressed_blocked", "suppressed_unknown", "attention_items",
        })

    def test_t11_cyclic_supervisor_reference_terminates(self):
        agents = [
            _team_agent("wFlat:p1", "tFlat", "wFlat", "working", tokens={"supervisor_pane_id": "wFlat:p2"}),
            _team_agent("wFlat:p2", "tFlat", "wFlat", "working", tokens={"supervisor_pane_id": "wFlat:p1"}),
            _team_agent("wArch:p1", "tArch", "wArch", "done", 5),
        ]
        workspaces = _team_workspaces(wArch="done")
        cluster_root_by_ws = WATCHER._build_workspace_cluster_roots(workspaces)
        self.assertEqual(WATCHER._find_active_working_roots(agents, workspaces, cluster_root_by_ws), {"wFlat"})
        self.assertEqual(self.summary(agents, workspaces)["attention_done"], 1)


def _write_fake_proc(
    proc_root: Path, pid: int, ppid: int, argv: list[str], pane_id: str | None = None
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (pdir / "stat").write_text(f"{pid} (proc) S {ppid} 1 1 0 -1 0\n", encoding="utf-8")
    env = f"PATH=/usr/bin\0HERDR_PANE_ID={pane_id}\0".encode() if pane_id else b"PATH=/usr/bin\0"
    (pdir / "environ").write_bytes(env)


class HeadlessBackgroundAgentTests(unittest.TestCase):
    def test_counts_deduped_headless_agents_and_skips_working_panes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            # Wrapper chain: timeout -> claude -p (pane not working) => counts as 1
            _write_fake_proc(proc_root, 100, 1, ["timeout", "60", "claude", "-p", "hi"], pane_id="w5GX:p2")
            _write_fake_proc(proc_root, 101, 100, ["claude", "-p", "hi"], pane_id="w5GX:p2")
            # Already working Herdr pane => deduped (0)
            _write_fake_proc(proc_root, 200, 1, ["agy", "--model", "x", "-p", "go"], pane_id="w2N0:p1G")
            # Codex exec with global -c option => counts as 1
            _write_fake_proc(proc_root, 300, 1, ["codex", "-c", "foo=bar", "exec", "task"], pane_id="w5H6:p7")
            # Interactive claude (no -p) => ignored (0)
            _write_fake_proc(proc_root, 400, 1, ["claude", "--model", "opus"], pane_id="w1:p1")
            # Interactive codex with -p profile (not exec) => ignored (0)
            _write_fake_proc(proc_root, 500, 1, ["codex", "-p", "myprofile"], pane_id="w1:p2")

            count = WATCHER.count_headless_background_agents({"w2N0:p1G"}, proc_root=proc_root)
            self.assertEqual(count, 2)

    def test_evaluate_live_agents_stays_active_while_headless_bg_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            _write_fake_proc(proc_root, 700, 1, ["claude", "-p", "work"], pane_id="w5GX:p2")
            with (
                patch.object(WATCHER, "verify_herdr"),
                patch.object(WATCHER, "list_agents", return_value=[agent("p1", "idle"), agent("p2", "done")]),
                patch.object(WATCHER, "DEFAULT_PROC_ROOT", proc_root),
            ):
                result, statuses = WATCHER.evaluate(LIVE_STATE)
            self.assertEqual(result, "active")
            self.assertIn("headless_bg=1", statuses)

    def test_live_agent_summary_adds_background_working_to_total_and_working(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            _write_fake_proc(proc_root, 800, 1, ["agy", "-p", "audit"], pane_id="w5H6:p7")
            agents = [_team_agent("wArch:p1", "tArch", "wArch", "working")]
            with (
                patch.object(WATCHER, "run_json", return_value=snapshot_payload(agents, tabs=TEAM_TABS,
                                                                                 workspaces=_team_workspaces(wArch="working"))),
                patch.object(WATCHER, "DEFAULT_PROC_ROOT", proc_root),
            ):
                summary = WATCHER.live_agent_summary()
            self.assertEqual(summary["working"], 2)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["background_working"], 1)

    def test_evaluate_live_agents_refuses_when_proc_root_unreadable(self) -> None:
        missing_proc = Path("/nonexistent/herdr-night-watch-proc-root")
        with (
            patch.object(WATCHER, "verify_herdr"),
            patch.object(WATCHER, "list_agents", return_value=[agent("p1", "idle")]),
            patch.object(WATCHER, "DEFAULT_PROC_ROOT", missing_proc),
        ):
            result, statuses = WATCHER.evaluate(LIVE_STATE)
        self.assertEqual(result, "refuse")
        self.assertIn("headless_bg=proc-unreadable", statuses)

    def test_unreadable_environ_counts_conservatively_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            _write_fake_proc(proc_root, 900, 1, ["codex", "--color", "never", "exec", "job"])
            with patch.object(WATCHER, "_read_proc_pane_id", side_effect=PermissionError("denied")):
                count = WATCHER.count_headless_background_agents(set(), proc_root=proc_root, strict=True)
            self.assertEqual(count, 1)

    def test_exited_wrapper_mid_scan_does_not_suppress_surviving_headless_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            _write_fake_proc(proc_root, 500, 1, ["timeout", "60", "claude", "-p", "hi"])
            _write_fake_proc(proc_root, 501, 500, ["claude", "-p", "hi"])
            real_read = WATCHER._read_proc_pane_id

            def wrapper_exits(pid_dir: Path) -> str | None:
                if pid_dir.name == "500":
                    raise FileNotFoundError("wrapper exited")
                return real_read(pid_dir)

            with patch.object(WATCHER, "_read_proc_pane_id", side_effect=wrapper_exits):
                count = WATCHER.count_headless_background_agents(set(), proc_root=proc_root, strict=True)
            self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
