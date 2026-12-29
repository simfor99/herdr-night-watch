"""Transport-only tests: no real watcher, agent, warning, or power command."""

import json
import os
from pathlib import Path
import queue
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import call, patch

from watcher import status_channel as channel

DIRECTORY = Path(__file__).resolve().parent
BOOT_TICKS = "134362026865000000"


class WslHealthTests(unittest.TestCase):
    def test_ram_uses_mem_available_and_rejects_missing_or_invalid_counters(self):
        for contents, expected in (
            ('MemTotal: 104 kB\nMemFree: 1 kB\nMemAvailable: 80 kB\n', 23),
            ('MemTotal: 100 kB\nMemAvailable: 100 kB', 0),
            ('MemTotal: 100 kB\nMemAvailable: 0 kB', 100),
            ('MemTotal: 100 kB\nMemFree: 20 kB', None),
            ('MemTotal: 100 kB\nMemAvailable: 101 kB', None),
            ('MemTotal: 0 kB\nMemAvailable: 0 kB', None),
            ('MemTotal: 100 kB\nMemAvailable: -1 kB', None),
            ('MemTotal: 100 kB\nMemAvailable: 2 MB', None),
            ('MemTotal: 100 kB\nMemAvailable: 0 kB\nMemAvailable: 100 kB', None),
        ):
            with self.subTest(contents=contents), patch.object(Path, 'read_text', return_value=contents):
                self.assertEqual(channel._wsl_ram_percent(), expected)

    def test_buddyinfo_sums_blocks_from_order_seven_across_nodes_and_zones(self):
        zone = 'Node 0, zone DMA32 90 80 70 60 50 40 30 2 3 4 5'
        other = 'Node 12, zone Normal 90 80 70 60 50 40 30 1 0 0 3'
        for contents, expected in (
            (f'{zone}\n\n{other}\n', 18),
            ('Node 0, zone Normal 90 80 70 60 50 40 30 0', 0),
            ('', None),
            ('Node 0, zone Normal 90 80 70 60 50 40 30', None),
            (f'{zone}\n{other.rsplit(" ", 1)[0]}', None),
            (f'{zone}\n{zone}', None),
            (f'{zone}\nmalformed row', None),
            (f'Node 0, zone Normal 0 0 0 0 0 0 0 {2**64}', None),
        ):
            with self.subTest(contents=contents), patch.object(Path, 'read_text', return_value=contents):
                self.assertEqual(channel._wsl_order7_blocks(), expected)
        with patch.object(Path, 'read_text', side_effect=PermissionError):
            self.assertIsNone(channel._wsl_ram_percent())
            self.assertIsNone(channel._wsl_order7_blocks())

    def test_guard_requires_active_timer_and_a_fresh_confirmed_run(self):
        timer = 'Id=buddyinfo-defrag-guard.timer\nLoadState=loaded\nActiveState=active'
        service = (
            'Id=buddyinfo-defrag-guard.service\nLoadState=loaded\nResult=success\n'
            'ExecMainCode=1\nExecMainStatus=0\nExecMainPID=42\n'
            'ExecMainStartTimestampMonotonic=879000000\nExecMainExitTimestampMonotonic=881000000'
        )

        def journal(status, timestamp='880000000'):
            return json.dumps({
                '__MONOTONIC_TIMESTAMP': timestamp,
                'MESSAGE': json.dumps({'mode': 'guard', 'status': status}),
            })

        for timer_fields, service_fields, log, expected in (
            (timer, service, journal('healthy'), (True, 1001.0)),
            (timer, service, journal('compacted'), (True, 1001.0)),
            (timer, service, journal('sudoers_missing'), None),
            (timer, service, journal('healthy', '878999999'), None),
            (timer, service, '', None),
            (timer, service.replace('ExecMainStatus=0', 'ExecMainStatus=1'), '', None),
            (timer, service.replace('881000000', '880000000'), '', None),
            (timer.replace('State=active', 'State=inactive'), service, '', (False, 1035.0)),
            (timer.replace('State=loaded', 'State=not-found'), service, '', None),
        ):
            probe = channel._GuardStatus()
            with (
                self.subTest(timer=timer_fields, service=service_fields, log=log),
                patch.object(channel.time, 'monotonic', return_value=1000),
                patch.object(probe, '_query', side_effect=[f'{timer_fields}\n\n{service_fields}', log]),
            ):
                probe._refresh()
                self.assertEqual(probe._sample, expected)

    def test_guard_snapshot_reuses_cache_and_never_returns_an_expired_result(self):
        probe = channel._GuardStatus()
        release = threading.Event()
        now = 100.0
        probe._sample = (False, 105.0)

        def timed_out():
            if not release.wait(3):
                raise AssertionError('test did not release guard probe')
            raise subprocess.TimeoutExpired('systemctl', 2)

        with (
            patch.object(channel.time, 'monotonic', side_effect=lambda: now),
            patch.object(probe, '_measure', side_effect=timed_out) as measure,
        ):
            try:
                self.assertIs(probe.snapshot(), False)
                first_thread = probe._thread
                now = 105.0
                for _ in range(3):
                    self.assertIsNone(probe.snapshot())
                    self.assertIs(probe._thread, first_thread)
            finally:
                release.set()
                probe._thread.join(timeout=3)
            self.assertFalse(probe._thread.is_alive())
            self.assertIsNone(probe._sample)
            now = 129.0
            self.assertIsNone(probe.snapshot())
            measure.assert_called_once()
            now = 130.0
            self.assertIsNone(probe.snapshot())
            probe._thread.join(timeout=3)
            self.assertEqual(measure.call_count, 2)

    def test_guard_close_raises_cleanup_failed_when_probe_thread_stays_alive(self):
        probe = channel._GuardStatus()
        started = threading.Event()
        release = threading.Event()

        def stuck_measure():
            started.set()
            if not release.wait(3):
                raise AssertionError('test did not release guard probe')
            return None

        with patch.object(probe, '_measure', side_effect=stuck_measure):
            try:
                self.assertIsNone(probe.snapshot())
                self.assertTrue(started.wait(timeout=2))
                with (
                    patch.object(probe._thread, 'join', return_value=None) as join,
                    self.assertRaises(channel.CleanupFailed),
                ):
                    probe.close()
                join.assert_called_once_with(timeout=2)
                self.assertTrue(probe._closed)
            finally:
                release.set()
                if probe._thread is not None:
                    probe._thread.join(timeout=3)


class StatusChannelTests(unittest.TestCase):
    def test_only_visible_quota_requests_authorize_qwen_refreshes(self):
        refresher = channel.QuotaRefresher(tools_dir=Path('/unused'))
        completed = queue.Queue()
        advance = queue.Queue()

        def wait_for_next_cycle(timeout):
            completed.put(None)
            return advance.get(timeout=3)

        def fake_fetch(argv, timeout_s, stop_event, start):
            if start is not None:
                start(argv)
            return Path(argv[0]).name

        with (
            patch.object(refresher._wake, 'wait', side_effect=wait_for_next_cycle),
            patch.object(channel, '_run_quota_fetcher', side_effect=fake_fetch) as fetch,
            patch.object(channel.subprocess, 'Popen') as popen,
        ):
            try:
                refresher.snapshot(show_qwen=True)
                completed.get(timeout=3)
                first = refresher.snapshot(show_qwen=True)
                self.assertIn('qwen', first['providers'])
                self.assertEqual(popen.call_count, 1)

                # Simulate the periodic timer with no new quota request:
                # Qwen does not re-run (opt-in), but preserves its valid reading.
                for generation in (2, 3):
                    advance.put(False)
                    completed.get(timeout=3)
                    self.assertEqual(refresher._generation, generation)
                    self.assertIn('agy', refresher._providers)
                    self.assertIn('qwen', refresher._providers)
                    self.assertEqual(popen.call_count, 1)
                self.assertEqual(fetch.call_count, 10)

                hidden = refresher.snapshot(show_qwen=False)
                self.assertNotIn('qwen', hidden['providers'])
                for _ in range(2):
                    waiting = refresher.snapshot(show_qwen=True)
                    self.assertNotIn('qwen', waiting['providers'])
                    self.assertEqual(waiting['quota_generation'], 3)
                advance.put(True)
                completed.get(timeout=3)
                current = refresher.snapshot(show_qwen=True)
                self.assertEqual(current['quota_generation'], 4)
                self.assertIn('qwen', current['providers'])
                self.assertEqual(popen.call_count, 2)
                # Base providers are still fresh, so only Qwen ran in generation 4.
                self.assertEqual(fetch.call_count, 11)
                self.assertNotIn('qwen', refresher.snapshot(show_qwen=False)['providers'])
            finally:
                refresher._stop.set()
                advance.put(True)
                refresher.stop()

    def test_qwen_refresh_only_runs_qwen_when_base_is_fresh_and_expires_after_ttl(self):
        clock = [100.0]
        refresher = channel.QuotaRefresher(
            tools_dir=Path('/unused'), refresh_interval=45.0, idle_pause=120.0,
        )
        completed = queue.Queue()
        advance = queue.Queue()
        started_calls = []
        base_fetchers = [
            'fetch_agy_quota.py', 'fetch_claude_quota.py', 'fetch_codex_quota.py',
        ]

        def wait_for_next_cycle(timeout):
            completed.put(None)
            return advance.get(timeout=3)

        def fake_fetch(argv, timeout_s, stop_event, start):
            name = channel._quota_fetcher_path(argv).name
            started_calls.append(name)
            if start is not None:
                start(argv)
            return f'{name}-gen'

        with (
            patch.object(channel.time, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(refresher._wake, 'wait', side_effect=wait_for_next_cycle),
            patch.object(channel, '_run_quota_fetcher', side_effect=fake_fetch),
            patch.object(channel.subprocess, 'Popen') as popen,
        ):
            try:
                refresher.snapshot(show_qwen=False)
                completed.get(timeout=3)
                self.assertEqual(sorted(started_calls), base_fetchers)
                started_calls.clear()

                # Enabling Qwen while base is fresh runs only Qwen (no double queries).
                clock[0] = 105.0
                refresher.snapshot(show_qwen=True)
                advance.put(True)
                completed.get(timeout=3)
                self.assertEqual(started_calls, ['fetch_qwen_quota.py'])
                self.assertEqual(popen.call_count, 1)
                snap2 = refresher.snapshot(show_qwen=True)
                self.assertEqual(snap2['quota_generation'], 2)
                self.assertEqual(snap2['providers']['agy'], 'fetch_agy_quota.py-gen')
                self.assertEqual(snap2['providers']['qwen'], 'fetch_qwen_quota.py-gen')
                started_calls.clear()

                # Polling before refresh_interval does not re-arm Qwen; automatic cycle at +45s keeps it.
                clock[0] = 149.0
                poll = refresher.snapshot(show_qwen=True)
                self.assertEqual(poll['quota_generation'], 2)
                self.assertFalse(refresher._qwen_requested)

                clock[0] = 150.0
                advance.put(False)
                completed.get(timeout=3)
                self.assertEqual(sorted(started_calls), base_fetchers)
                self.assertEqual(popen.call_count, 1)
                self.assertEqual(refresher._generation, 3)
                self.assertEqual(refresher._providers['qwen'], 'fetch_qwen_quota.py-gen')
                started_calls.clear()

                # Automatic cycle after Qwen TTL expires (105 + 120 = 225) drops Qwen.
                clock[0] = 226.0
                advance.put(False)
                completed.get(timeout=3)
                self.assertNotIn('fetch_qwen_quota.py', started_calls)
                self.assertEqual(popen.call_count, 1)
                self.assertEqual(refresher._generation, 4)
                self.assertNotIn('qwen', refresher._providers)
                started_calls.clear()

                # Re-enabling Qwen refreshes it; hiding it removes it and keeps it absent.
                refresher.snapshot(show_qwen=True)
                advance.put(True)
                completed.get(timeout=3)
                self.assertEqual(started_calls, ['fetch_qwen_quota.py'])
                self.assertIn('qwen', refresher._providers)
                started_calls.clear()

                hidden = refresher.snapshot(show_qwen=False)
                self.assertNotIn('qwen', hidden['providers'])
                advance.put(False)
                completed.get(timeout=3)
                self.assertNotIn('fetch_qwen_quota.py', started_calls)
                self.assertNotIn('qwen', refresher._providers)
            finally:
                refresher._stop.set()
                advance.put(True)
                refresher.stop()

    def test_qwen_missing_fetcher_is_preserved_only_while_valid_and_enabled(self):
        clock = [10.0]
        with tempfile.TemporaryDirectory() as folder:
            tools_dir = Path(folder)
            (tools_dir / 'fetch_agy_quota.py').write_text("print('ok')\n", encoding='utf-8')
            (tools_dir / 'fetch_codex_quota.py').write_text("print('ok')\n", encoding='utf-8')
            (tools_dir / 'fetch_claude_quota.py').write_text("print('ok')\n", encoding='utf-8')
            # fetch_qwen_quota.py is absent.

            refresher = channel.QuotaRefresher(
                tools_dir=tools_dir, refresh_interval=45.0, idle_pause=120.0,
            )
            completed = queue.Queue()
            advance = queue.Queue()

            def wait_for_next_cycle(timeout):
                completed.put(None)
                return advance.get(timeout=3)

            with (
                patch.object(channel.time, 'monotonic', side_effect=lambda: clock[0]),
                patch.object(refresher._wake, 'wait', side_effect=wait_for_next_cycle),
                patch.object(channel, '_run_quota_fetcher', return_value='ok\n'),
            ):
                try:
                    refresher.snapshot(show_qwen=True)
                    completed.get(timeout=3)
                    snap1 = refresher.snapshot(show_qwen=True)
                    self.assertIn('qwen', snap1['providers'])
                    self.assertEqual(snap1['missing_fetchers'], ['qwen'])

                    clock[0] = 54.0
                    snap1_poll = refresher.snapshot(show_qwen=True)
                    self.assertEqual(snap1_poll['quota_generation'], 1)
                    self.assertFalse(refresher._qwen_requested)

                    clock[0] = 56.0
                    advance.put(False)
                    completed.get(timeout=3)
                    self.assertEqual(refresher._generation, 2)
                    self.assertIn('qwen', refresher._providers)
                    self.assertEqual(refresher._missing_fetchers, ['qwen'])

                    clock[0] = 135.0
                    advance.put(False)
                    completed.get(timeout=3)
                    self.assertEqual(refresher._generation, 3)
                    self.assertNotIn('qwen', refresher._providers)
                    self.assertEqual(refresher._missing_fetchers, [])
                finally:
                    refresher._stop.set()
                    advance.put(True)
                    refresher.stop()

    def test_reap_quota_group_succeeds_when_empty_observed_at_grace_deadline(self):
        child = unittest.mock.MagicMock()
        child.pid = 4321
        # Simulate SIGTERM grace expiring with live members, then monotonic clock
        # reaching the SIGKILL grace deadline right before empty is observed.
        monotonic_values = iter([100.0, 100.1, 100.4, 100.5, 101.0, 101.5])
        with (
            patch.object(channel.os, 'killpg') as killpg,
            patch.object(channel.time, 'sleep'),
            patch.object(channel.time, 'monotonic', side_effect=monotonic_values),
            patch.object(
                channel,
                '_group_has_live_members',
                side_effect=[True, True, True, False, False],
            ) as live_members,
        ):
            channel._reap_quota_group(child)
        self.assertEqual(killpg.call_args_list, [
            call(4321, signal.SIGTERM),
            call(4321, signal.SIGKILL),
            call(4321, signal.SIGKILL),
        ])
        self.assertEqual(live_members.call_args_list, [call(4321)] * 5)
        self.assertIsNone(next(monotonic_values, None))
        child.wait.assert_called_once()
        self.assertGreater(child.wait.call_args.kwargs['timeout'], 0)

    def test_relative_tools_dir_executes_local_script_without_path_lookup(self):
        with tempfile.TemporaryDirectory() as folder:
            cwd = Path(folder) / 'cwd'
            path_dir = Path(folder) / 'path_bin'
            cwd.mkdir()
            path_dir.mkdir()
            cwd_script = cwd / 'fetch_agy_quota.py'
            cwd_script.write_text(f"#!{sys.executable}\nprint('from-cwd')\n", encoding='utf-8')
            cwd_script.chmod(0o755)
            path_script = path_dir / 'fetch_agy_quota.py'
            path_script.write_text(f"#!{sys.executable}\nprint('from-path')\n", encoding='utf-8')
            path_script.chmod(0o755)

            prev_cwd = os.getcwd()
            try:
                os.chdir(cwd)
                with patch.dict(os.environ, {'PATH': f'{path_dir}{os.pathsep}{os.environ.get("PATH", "")}'}):
                    resolved = channel._resolve_fetcher_script(Path('.'), 'fetch_agy_quota.py')
                    self.assertTrue(resolved.is_absolute())
                    self.assertEqual(resolved, Path(os.path.abspath(cwd_script)))

                    specs = dict((name, argv) for name, argv, _ in channel._quota_fetcher_specs(Path('.'), show_qwen=False))
                    self.assertEqual(specs['agy'], [sys.executable, str(resolved)])
                    self.assertTrue(os.path.isabs(specs['agy'][1]))

                    # Even a bare relative script name must execute CWD's file, never PATH's.
                    self.assertEqual(
                        channel._run_quota_fetcher(['fetch_agy_quota.py'], 5.0, threading.Event()),
                        'from-cwd\n',
                    )
                    self.assertEqual(
                        channel._run_quota_fetcher(specs['agy'], 5.0, threading.Event()),
                        'from-cwd\n',
                    )
            finally:
                os.chdir(prev_cwd)

    def test_tools_dir_with_symlink_before_parent_resolves_target_script(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lexical_tools = root / 'tools'
            lexical_tools.mkdir()
            lexical_script = lexical_tools / 'fetch_agy_quota.py'
            lexical_script.write_text(f"#!{sys.executable}\nprint('from-lexical')\n", encoding='utf-8')
            lexical_script.chmod(0o755)

            release_app = root / 'releases' / 'v1' / 'app'
            release_tools = root / 'releases' / 'v1' / 'tools'
            release_app.mkdir(parents=True)
            release_tools.mkdir(parents=True)
            target_script = release_tools / 'fetch_agy_quota.py'
            target_script.write_text(f"#!{sys.executable}\nprint('from-symlink-target')\n", encoding='utf-8')
            target_script.chmod(0o755)

            current_link = root / 'current'
            current_link.symlink_to(release_app)
            tools_dir = current_link / '..' / 'tools'

            resolved = channel._resolve_fetcher_script(tools_dir, 'fetch_agy_quota.py')
            self.assertTrue(resolved.is_absolute())
            self.assertEqual(resolved, (tools_dir / 'fetch_agy_quota.py').absolute())
            self.assertNotEqual(resolved, Path(os.path.abspath(tools_dir / 'fetch_agy_quota.py')))
            self.assertEqual(resolved.resolve(), target_script.resolve())

            specs = dict((name, argv) for name, argv, _ in channel._quota_fetcher_specs(tools_dir, show_qwen=False))
            self.assertEqual(specs['agy'], [sys.executable, str(resolved)])
            self.assertEqual(
                channel._run_quota_fetcher(specs['agy'], 5.0, threading.Event()),
                'from-symlink-target\n',
            )

    def test_expired_qwen_is_omitted_from_snapshot_and_missing_fetchers_during_base_refresh(self):
        for qwen_present in (True, False):
            with self.subTest(qwen_present=qwen_present), tempfile.TemporaryDirectory() as folder:
                tools_dir = Path(folder)
                (tools_dir / 'fetch_agy_quota.py').write_text("print('ok')\n", encoding='utf-8')
                (tools_dir / 'fetch_codex_quota.py').write_text("print('ok')\n", encoding='utf-8')
                (tools_dir / 'fetch_claude_quota.py').write_text("print('ok')\n", encoding='utf-8')
                if qwen_present:
                    (tools_dir / 'fetch_qwen_quota.py').write_text("print('ok')\n", encoding='utf-8')

                clock = [10.0]
                refresher = channel.QuotaRefresher(
                    tools_dir=tools_dir, refresh_interval=45.0, idle_pause=120.0,
                )
                completed = queue.Queue()
                advance = queue.Queue()
                base_started = threading.Event()
                release_base = threading.Event()
                block_base = [False]
                qwen_round = [0]
                started_calls = []

                def wait_for_next_cycle(timeout):
                    completed.put(None)
                    return advance.get(timeout=3)

                def fake_fetch(argv, timeout_s, stop_event, start):
                    script_path = channel._quota_fetcher_path(argv)
                    name = script_path.name
                    started_calls.append(name)
                    if not script_path.is_file():
                        return None
                    if name == 'fetch_agy_quota.py' and block_base[0]:
                        base_started.set()
                        if not release_base.wait(timeout=3):
                            raise AssertionError('base refresh was not released')
                    if name == 'fetch_qwen_quota.py':
                        qwen_round[0] += 1
                        return f'qwen-gen-{qwen_round[0]}\n'
                    return f'{name}-ok\n'

                with (
                    patch.object(
                        channel,
                        '_resolve_fetcher_script',
                        side_effect=lambda folder, name: Path(os.path.abspath(folder / name)),
                    ),
                    patch.object(channel.time, 'monotonic', side_effect=lambda: clock[0]),
                    patch.object(refresher._wake, 'wait', side_effect=wait_for_next_cycle),
                    patch.object(channel, '_run_quota_fetcher', side_effect=fake_fetch),
                ):
                    try:
                        refresher.snapshot(show_qwen=True)
                        completed.get(timeout=3)
                        snap1 = refresher.snapshot(show_qwen=True)
                        self.assertEqual(snap1['quota_generation'], 1)
                        self.assertIn('qwen', snap1['providers'])
                        if qwen_present:
                            self.assertEqual(snap1['providers']['qwen'], 'qwen-gen-1\n')
                            self.assertNotIn('missing_fetchers', snap1)
                        else:
                            self.assertIsNone(snap1['providers']['qwen'])
                            self.assertEqual(snap1['missing_fetchers'], ['qwen'])

                        # Keep session active without re-arming Qwen (< refresh_interval).
                        clock[0] = 50.0
                        refresher.snapshot(show_qwen=True)
                        started_calls.clear()

                        # Advance past Qwen TTL (10 + 120 = 130) and start a base-only refresh.
                        clock[0] = 135.0
                        block_base[0] = True
                        advance.put(False)
                        self.assertTrue(base_started.wait(timeout=3))

                        during_base = refresher.snapshot(show_qwen=True)
                        self.assertTrue(during_base['in_flight'])
                        self.assertEqual(during_base['quota_generation'], 1)
                        self.assertNotIn('qwen', during_base['providers'])
                        self.assertNotIn('missing_fetchers', during_base)
                        self.assertTrue(refresher._qwen_requested)
                        self.assertTrue(refresher._wake.is_set())

                        block_base[0] = False
                        release_base.set()
                        completed.get(timeout=3)
                        self.assertEqual(refresher._generation, 2)
                        self.assertNotIn('qwen', refresher._providers)
                        self.assertEqual(refresher._missing_fetchers, [])
                        self.assertTrue(refresher._qwen_requested)
                        started_calls.clear()

                        # Next cycle runs Qwen only and restores current data / missing status.
                        advance.put(True)
                        completed.get(timeout=3)
                        self.assertEqual(started_calls, ['fetch_qwen_quota.py'])
                        snap3 = refresher.snapshot(show_qwen=True)
                        self.assertEqual(snap3['quota_generation'], 3)
                        self.assertFalse(refresher._qwen_requested)
                        if qwen_present:
                            self.assertEqual(snap3['providers']['qwen'], 'qwen-gen-2\n')
                            self.assertNotIn('missing_fetchers', snap3)
                        else:
                            self.assertIsNone(snap3['providers']['qwen'])
                            self.assertEqual(snap3['missing_fetchers'], ['qwen'])
                    finally:
                        release_base.set()
                        refresher._stop.set()
                        advance.put(True)
                        refresher.stop()

    def test_disabling_qwen_before_popen_skips_the_fetcher(self):
        reached_path_check = threading.Event()
        continue_to_spawn = threading.Event()

        def is_file(path):
            if path.name != 'fetch_qwen_quota.py':
                return False
            reached_path_check.set()
            return continue_to_spawn.wait(timeout=3)

        refresher = channel.QuotaRefresher(tools_dir=Path('/unused'))
        with (
            patch.object(channel, '_resolve_fetcher_script', side_effect=lambda folder, name: folder / name),
            patch.object(channel.Path, 'is_file', autospec=True, side_effect=is_file),
            patch.object(channel.subprocess, 'Popen', side_effect=OSError) as popen,
        ):
            try:
                try:
                    refresher.snapshot(show_qwen=True)
                    self.assertTrue(reached_path_check.wait(timeout=3))
                    refresher.snapshot(show_qwen=False)
                finally:
                    continue_to_spawn.set()
                # Let the current generation finish before shutdown can suppress a spawn.
                deadline = time.monotonic() + 3
                while refresher.snapshot(show_qwen=False)['pending']:
                    if time.monotonic() >= deadline:
                        self.fail('quota generation did not finish')
                    time.sleep(0.01)
                popen.assert_not_called()
            finally:
                refresher.stop()

    def test_cleanup_failure_is_terminal_before_other_provider_finishes(self):
        other_running = threading.Event()
        release_other = threading.Event()
        failure = channel.CleanupFailed('unconfirmed group cleanup')

        def fetch(argv, timeout_s, stop_event, start):
            if Path(argv[-1]).name == 'fetch_agy_quota.py':
                other_running.set()
                release_other.wait(timeout=5)
            elif Path(argv[-1]).name == 'fetch_codex_quota.py':
                if not other_running.wait(timeout=3):
                    raise AssertionError('other provider did not start')
                raise failure

        refresher = channel.QuotaRefresher(tools_dir=Path('/unused'))
        with patch.object(channel, '_run_quota_fetcher', side_effect=fetch):
            try:
                refresher.snapshot(show_qwen=False)
                self.assertTrue(refresher._stop.wait(timeout=3))
                self.assertTrue(refresher._thread.is_alive())
                with self.assertRaises(channel.CleanupFailed) as caught:
                    refresher.snapshot(show_qwen=False)
                self.assertIs(caught.exception, failure)
            finally:
                release_other.set()
                with self.assertRaises(channel.CleanupFailed):
                    refresher.stop()

    def test_cleanup_failure_after_successful_generation_closes_transport(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'fetch_agy_quota.py').write_text("print('prior generation')\n")
            child = self.start(
                "    return {'failed': arm_failure()}",
                f"""
os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}
refresher = channel.QuotaRefresher()
channel.QuotaRefresher = lambda: refresher
fail_cleanup = False
reap_group = channel._reap_quota_group
def reap_then_fail(child):
    reap_group(child)
    if fail_cleanup:
        raise channel.CleanupFailed('unconfirmed group cleanup')
channel._reap_quota_group = reap_then_fail
def arm_failure():
    global fail_cleanup
    fail_cleanup = True
    refresher._wake.set()
    return refresher._stop.wait(timeout=3)
""",
            )
            deadline = time.monotonic() + 3
            request_id = 1
            while True:
                child.stdin.write((json.dumps({'version': 1, 'op': 'quotas', 'id': request_id}) + '\n').encode())
                child.stdin.flush()
                quotas = self.response(child)['quotas']
                if not quotas['pending']:
                    break
                self.assertLess(time.monotonic(), deadline)
                request_id += 1
                time.sleep(0.01)
            self.assertEqual(quotas['quota_generation'], 1)
            self.assertEqual(quotas['providers']['agy'], 'prior generation\n')
            self.request(child, request_id + 1)
            self.assertTrue(self.response(child)['status']['failed'])
            child.stdin.write(b'{"version":1,"id":1000,"op":"quotas"}\n')
            child.stdin.flush()
            self.assertTrue(select.select([child.stdout], [], [], 4)[0], 'status helper did not close')
            self.assertEqual(child.stdout.readline(), b'')
            self.assertNotEqual(child.wait(timeout=4), 0)
            self.assertIn(b'CleanupFailed: unconfirmed group cleanup', child.stderr.read())

    def test_group_scan_only_reads_stat_for_candidate_members(self):
        with (
            patch.object(channel.os, 'listdir', return_value=['self', '10', '11', '12', '13', '14']),
            patch.object(channel.os, 'getpgid', side_effect=[
                99, ProcessLookupError(), 42, 42, 42,
            ]),
            patch.object(channel.Path, 'read_bytes', autospec=True, side_effect=[
                b'12 (name with ) parens) Z 1 42',
                b'13 (reused pid) S 1 99',
                b'14 (member) S 1 42',
            ]) as read_stat,
        ):
            self.assertTrue(channel._group_has_live_members(42))
            self.assertEqual(read_stat.call_args_list, [
                call(Path('/proc/12/stat')),
                call(Path('/proc/13/stat')),
                call(Path('/proc/14/stat')),
            ])

    def test_group_scan_rechecks_missing_stat(self):
        for current_group in (ProcessLookupError(), 99, 42):
            with (
                self.subTest(current_group=current_group),
                patch.object(channel.os, 'listdir', return_value=['10']),
                patch.object(channel.os, 'getpgid', side_effect=[42, current_group]),
                patch.object(channel.Path, 'read_bytes', side_effect=FileNotFoundError),
            ):
                if current_group == 42:
                    with self.assertRaises(FileNotFoundError):
                        channel._group_has_live_members(42)
                else:
                    self.assertFalse(channel._group_has_live_members(42))

    def start(self, body, setup="", helper_dir=DIRECTORY):
        script = f"""import sys,types,os,time,signal
sys.path.insert(0,{str(helper_dir)!r})
import status_channel as channel
from unittest.mock import patch
patch.object(os, 'statvfs', side_effect=OSError('no disk fixture')).start()
patch.object(channel, '_wsl_ram_percent', return_value=None).start()
patch.object(channel, '_wsl_order7_blocks', return_value=None).start()
patch.object(channel._GuardStatus, '_measure', return_value=None).start()
{setup}
def payload():
{body}
watcher=types.SimpleNamespace(_STATUS_DEADLINE=None,status_payload=payload)
raise SystemExit(channel.serve(watcher))
"""
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "HERDR_STATUS_WINDOWS_BOOT_TICKS": BOOT_TICKS},
        )
        self.addCleanup(self.cleanup, child)
        return child

    def cleanup(self, child):
        if child.poll() is None:
            child.stdin.close()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        if not child.stdin.closed:
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass
        child.stdout.close()
        child.stderr.close()

    def request(self, child, request_id=1):
        child.stdin.write(
            (
                json.dumps({"version": 1, "op": "status", "id": request_id}) + "\n"
            ).encode()
        )
        child.stdin.flush()

    def response(self, child, timeout=4):
        return json.loads(self.response_line(child, timeout))

    def response_line(self, child, timeout=4):
        self.assertTrue(
            select.select([child.stdout], [], [], timeout)[0], "response deadline"
        )
        line = child.stdout.readline()
        self.assertTrue(line, "channel closed without a final frame")
        return line

    def test_status_reports_disk_with_df_rounding_and_survives_statvfs_failure(self):
        setup = """
disk = types.SimpleNamespace(f_blocks=100, f_bfree=70, f_bavail=59,
                             f_bsize=4096, f_frsize=1024)
def statvfs(path):
    assert path == '/'
    if not hasattr(disk, 'sampled'):
        disk.sampled = True
        return disk
    raise OSError('statvfs failed')
os.statvfs = statvfs
"""
        child = self.start("    return {'ok': True}", setup)
        self.request(child)
        self.assertEqual(self.response(child)['status'], {
            'ok': True,
            'wsl_disk': {
                'total_bytes': 102400, 'available_bytes': 60416, 'used_percent': 34,
            },
        })
        self.request(child, 2)
        self.assertEqual(self.response(child)['status'], {'ok': True})

    def test_oversized_status_frame_omits_optional_disk_data(self):
        response = {'version': 1, 'id': 42, 'status': {'ok': True}}
        original = channel._response_frame(response)
        with patch.object(channel, 'MAX_FRAME', len(original.encode('utf-8'))):
            self.assertEqual(channel._response_frame({
                **response, 'status': {
                    'ok': True, 'wsl_disk': {'total_bytes': 102400},
                    'wsl_health': {'ram_percent': 55},
                },
            }), original)

    def test_status_uses_current_health_and_discards_injected_sensor_data(self):
        setup = """
patch.object(channel, '_wsl_ram_percent', side_effect=[37, None]).start()
patch.object(channel, '_wsl_order7_blocks', side_effect=[0, None]).start()
patch.object(channel._GuardStatus, 'snapshot', side_effect=[False, None]).start()
"""
        child = self.start(
            "    return {'ok': True, 'wsl_health': {'ram_percent': 99}, 'wsl_disk': {'used_percent': 99}}",
            setup,
        )
        self.request(child)
        self.assertEqual(self.response(child)['status'], {
            'ok': True, 'wsl_health': {'ram_percent': 37, 'order7_blocks': 0, 'guard_active': False},
        })
        self.request(child, 2)
        self.assertEqual(self.response(child)['status'], {'ok': True})

    def test_in_flight_guard_probe_keeps_status_and_eof_responsive(self):
        with tempfile.TemporaryDirectory() as folder:
            pidfile = Path(folder) / 'guard_pid'
            command = (
                'import os, time; from pathlib import Path; '
                f'Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)'
            )
            child = self.start("    return {'ok': True}", f"""
real_popen = channel.subprocess.Popen
def popen(arguments, **options):
    assert arguments[0] == '/usr/bin/systemctl'
    return real_popen([sys.executable, '-c', {command!r}], **options)
channel.subprocess.Popen = popen
guard = channel._GuardStatus()
guard._measure = lambda: guard._query('/usr/bin/systemctl')
channel._GuardStatus = lambda: guard
""")
            self.request(child)
            self.assertEqual(self.response(child, timeout=1)['status'], {'ok': True})
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    pid = int(pidfile.read_text())
                    break
                except (FileNotFoundError, ValueError):
                    pass
                time.sleep(0.01)
            else:
                self.fail('guard probe did not start')
            self.request(child, 2)
            self.assertEqual(self.response(child, timeout=1)['status'], {'ok': True})
            child.stdin.close()
            self.assertTrue(self.response(child, timeout=1)['closed'])
            self.assertEqual(child.wait(timeout=2), 0)
            self.assertIn(self.process_state(pid), {b'Z', b'X'})

    def test_stuck_guard_probe_fails_closed_without_closed_ack_and_runs_cleanup(self):
        child = self.start(
            "    return {'ok': True}",
            """
import json, threading

events = []
started = threading.Event()
release = threading.Event()

def stuck_measure():
    started.set()
    release.wait(10)
    return None

guard = channel._GuardStatus()
guard._measure = stuck_measure
real_guard_close = guard.close
def tracked_guard_close():
    assert started.wait(timeout=2), 'guard probe did not start'
    try:
        return real_guard_close()
    except channel.CleanupFailed:
        events.append('guard_close_failed')
        raise
guard.close = tracked_guard_close
channel._GuardStatus = lambda: guard

real_refresher = channel.QuotaRefresher()
real_stop = real_refresher.stop
def tracked_stop():
    events.append('quota_stop')
    return real_stop()
real_refresher.stop = tracked_stop
channel.QuotaRefresher = lambda: real_refresher

class DummyChild:
    pid = 999999

dummy_child = DummyChild()
with channel._children_lock:
    channel._children.add(dummy_child)

def fake_reap(proc):
    events.append(['reap', proc.pid])
    with channel._children_lock:
        channel._children.discard(proc)
    print('CLEANUP_EVENTS:' + json.dumps(events), file=sys.stderr, flush=True)
channel.reap = fake_reap
""",
        )
        self.request(child)
        self.assertEqual(self.response(child, timeout=2)['status'], {'ok': True})
        child.stdin.close()
        self.assertNotEqual(child.wait(timeout=5), 0)
        self.assertEqual(child.stdout.read(), b'')
        stderr = child.stderr.read()
        self.assertIn(b'CleanupFailed: Guard probe shutdown not confirmed', stderr)
        cleanup_lines = [line for line in stderr.splitlines() if line.startswith(b'CLEANUP_EVENTS:')]
        self.assertEqual(len(cleanup_lines), 1)
        self.assertEqual(
            json.loads(cleanup_lines[0].split(b':', 1)[1]),
            ['guard_close_failed', 'quota_stop', ['reap', 999999]],
        )

    def test_reuse_and_log_isolation_and_boot_marker(self):
        child = self.start(
            "    print('maintenance log')\n    return {'pid':os.getpid(),'boot':watcher._STATUS_WINDOWS_BOOT_ID}"
        )
        self.request(child)
        first = self.response(child)
        self.request(child, 2)
        second = self.response(child)
        self.assertEqual(first["status"]["pid"], second["status"]["pid"])
        self.assertEqual(second["sequence"], 2)
        self.assertEqual(second["status"]["boot"], "2026-10-11T14:31:26.5000000Z")
        self.assertIn("generated_unix_ms", second)
        child.stdin.close()
        self.assertTrue(self.response(child)["closed"])
        child.wait(timeout=3)
        self.assertEqual(child.stderr.read().count(b"maintenance log"), 2)

    def test_bad_protocol_is_error_not_off(self):
        child = self.start("    return {}")
        child.stdin.write(b'{"version":9,"id":1,"op":"status"}\n')
        child.stdin.flush()
        result = self.response(child)
        self.assertIn("error", result)
        self.assertNotIn("status", result)

    def test_request_alarm_bounds_hang(self):
        child = self.start(
            "    time.sleep(30)\n    return {}", "channel.REQUEST_SECONDS=0.1"
        )
        self.request(child)
        result = self.response(child, 2)
        self.assertIn("TimeoutError", result["error"])
        child.stdin.close()
        self.assertTrue(self.response(child)["closed"])

    def test_child_signals_are_unblocked(self):
        body = "    result=channel.run_bounded([sys.executable,'-c','import signal;print(sorted(signal.pthread_sigmask(signal.SIG_BLOCK,[])))'],watcher._STATUS_DEADLINE)\n    return {'mask':result.stdout.strip()}"
        child = self.start(body)
        self.request(child)
        self.assertEqual(self.response(child)["status"]["mask"], "[]")

    def test_eof_cleans_command_and_grandchild(self):
        with tempfile.TemporaryDirectory() as folder:
            pidfile = Path(folder) / "pids"
            code = f"import os,subprocess,sys,time;child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);open({str(pidfile)!r},'w').write(str(os.getpid())+' '+str(child.pid));time.sleep(60)"
            child = self.start(
                f"    channel.run_bounded([sys.executable,'-c',{code!r}],watcher._STATUS_DEADLINE)\n    return {{}}"
            )
            self.request(child)
            deadline = time.monotonic() + 3
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(pidfile.exists())
            pids = [int(x) for x in pidfile.read_text().split()]
            child.stdin.close()
            self.assertTrue(self.response(child)["closed"])
            child.wait(timeout=3)
            for pid in pids:
                stat = Path(f"/proc/{pid}/stat")
                self.assertTrue(
                    not stat.exists() or stat.read_text().split()[2] == "Z",
                    f"live descendant {pid}",
                )

    def test_oversized_request_closes_channel(self):
        child = self.start("    return {}")
        try:
            child.stdin.write(b"x" * (256 * 1024 + 1) + b"\n")
            child.stdin.flush()
        except BrokenPipeError:
            pass
        self.assertTrue(self.response(child)["closed"])
        child.wait(timeout=3)


    def test_close_reported_during_reader_start_still_confirms(self):
        # Deliver the reader's cancellation signal before start() returns.
        setup = '''
import threading
real_start = threading.Thread.start
def start_and_wait_for_cancellation(self):
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        real_start(self)
        self.join(timeout=3)
        assert not self.is_alive(), "reader did not exit"
        assert signal.SIGTERM in signal.sigpending(), "reader did not signal cancellation"
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
threading.Thread.start = start_and_wait_for_cancellation
'''
        for reason, frame in (
            ('EOF after a valid request', b'{"version":1,"id":1,"op":"status"}\n'),
            ('oversized frame', b'x' * (channel.MAX_FRAME + 1)),
        ):
            with self.subTest(reason=reason):
                child = self.start("    raise AssertionError('unexpected status request')", setup)
                child.stdin.write(frame)
                child.stdin.close()
                self.assertEqual(self.response_line(child, timeout=6), b'{"version": 1, "closed": true}\n')
                self.assertEqual(child.wait(timeout=3), 0)
                self.assertEqual(child.stdout.read(), b'')
                self.assertEqual(child.stderr.read(), b'')

    def test_quotas_op_is_non_blocking_and_delivers_provider_payloads(self):
        with tempfile.TemporaryDirectory() as folder:
            tools_dir = Path(folder) / 'tools'
            tools_dir.mkdir()
            helper_dir = Path(folder) / 'watcher'
            helper_dir.mkdir()
            shutil.copyfile(DIRECTORY / 'status_channel.py', helper_dir / 'status_channel.py')
            (tools_dir / 'fetch_agy_quota.py').write_text("print('{\"accounts\":[]}')\n", encoding='utf-8')
            # A partial upgrade can still leave the retired script on disk.
            glm_marker = tools_dir / 'glm-started'
            glm_sh = tools_dir / 'fetch_glm.sh'
            glm_sh.write_text('#!/bin/sh\ntouch "${0%/*}/glm-started"\necho "{}"\n', encoding='utf-8')
            glm_sh.chmod(0o755)
            (tools_dir / 'fetch_codex_quota.py').write_text("print('{\"week\":{\"remaining_percent\":50}}')\n", encoding='utf-8')
            (tools_dir / 'fetch_claude_quota.py').write_text("import sys; print('{\"week\":{\"used_percentage\":10}}')\n", encoding='utf-8')
            (tools_dir / 'fetch_qwen_quota.py').write_text("print('{\"month\":{\"remaining_percent\":80}}')\n", encoding='utf-8')

            setup = "os.environ.pop('HERDR_NIGHT_WATCH_TOOLS', None)"
            child = self.start("    return {'ok': True}", setup, helper_dir=helper_dir)
            # First quotas request returns immediately without blocking status.
            child.stdin.write((json.dumps({'version': 1, 'op': 'quotas', 'id': 1, 'show_qwen': False}) + '\n').encode())
            child.stdin.flush()
            first = self.response(child, timeout=2)
            self.assertEqual(first['id'], 1)
            self.assertIn('quotas', first)

            # Interleaved status request answers immediately on the same persistent channel.
            self.request(child, request_id=2)
            status_reply = self.response(child, timeout=2)
            self.assertEqual(status_reply['status'], {'ok': True})

            # Poll until background fetch generation >= 1 completes.
            deadline = time.monotonic() + 5.0
            req_id = 3
            quotas = first['quotas']
            while quotas.get('pending') and time.monotonic() < deadline:
                time.sleep(0.05)
                child.stdin.write((json.dumps({'version': 1, 'op': 'quotas', 'id': req_id, 'show_qwen': False}) + '\n').encode())
                child.stdin.flush()
                quotas = self.response(child, timeout=2)['quotas']
                req_id += 1
            self.assertFalse(quotas['pending'])
            self.assertGreaterEqual(quotas['quota_generation'], 1)
            self.assertIn('accounts', quotas['providers']['agy'])
            self.assertNotIn('glm', quotas['providers'])
            self.assertNotIn('missing_fetchers', quotas)
            self.assertFalse(glm_marker.exists())
            self.assertIn('remaining_percent', quotas['providers']['codex'])
            self.assertIn('used_percentage', quotas['providers']['claude'])
            self.assertNotIn('qwen', quotas['providers'])

            # Enabling show_qwen wakes the refresher and populates qwen on the next generation.
            prev_gen = quotas['quota_generation']
            deadline = time.monotonic() + 5.0
            while quotas.get('quota_generation', 0) <= prev_gen and time.monotonic() < deadline:
                child.stdin.write((json.dumps({'version': 1, 'op': 'quotas', 'id': req_id, 'show_qwen': True}) + '\n').encode())
                child.stdin.flush()
                quotas = self.response(child, timeout=2)['quotas']
                req_id += 1
                time.sleep(0.05)
            self.assertGreater(quotas['quota_generation'], prev_gen)
            self.assertIn('remaining_percent', quotas['providers']['qwen'])
            self.assertNotIn('glm', quotas['providers'])
            self.assertFalse(glm_marker.exists())

            child.stdin.close()
            self.assertTrue(self.response(child)['closed'])
            child.wait(timeout=3)

    def test_oversized_quota_frames_keep_other_providers_and_channel(self):
        fetchers = {
            'agy': 'fetch_agy_quota.py',
            'codex': 'fetch_codex_quota.py',
            'claude': 'fetch_claude_quota.py',
            'qwen': 'fetch_qwen_quota.py',
        }
        for qwen_size, omitted in ((61 * 1024, {'agy', 'codex'}), (8, {'agy'})):
            with self.subTest(qwen_size=qwen_size), tempfile.TemporaryDirectory() as folder:
                # AGY is smaller in raw UTF-8 than Codex but larger once JSON-encoded.
                data = {
                    'agy': 'é' * (60 * 1024 // 2),
                    'codex': '\\' * (61 * 1024 // 2),
                    'claude': '\\' * (60 * 1024 // 2),
                    'qwen': 'z' * qwen_size,
                }
                outputs = {
                    name: json.dumps({'data': value}, ensure_ascii=False) + '\n'
                    for name, value in data.items()
                }
                for name, filename in fetchers.items():
                    payload = outputs[name].encode('utf-8')
                    self.assertLessEqual(len(payload), 64 * 1024)
                    script = Path(folder) / filename
                    script.write_text(
                        f'#!{sys.executable}\nimport sys\nsys.stdout.buffer.write({payload!r})\n',
                        encoding='utf-8',
                    )
                    script.chmod(0o755)
                child = self.start(
                    "    return {'ok': True}",
                    f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}",
                )
                deadline = time.monotonic() + 5.0
                request_id = 0
                while True:
                    request_id += 1
                    child.stdin.write((json.dumps({
                        'version': 1, 'op': 'quotas', 'id': request_id, 'show_qwen': True,
                    }) + '\n').encode())
                    child.stdin.flush()
                    line = self.response_line(child)
                    self.assertTrue(line.endswith(b'\n'))
                    self.assertLessEqual(len(line), 256 * 1024)
                    reply = json.loads(line)
                    self.assertEqual(reply['id'], request_id)
                    quotas = reply['quotas']
                    if not quotas['pending']:
                        break
                    self.assertLess(time.monotonic(), deadline, 'quota generation did not finish')
                    time.sleep(0.02)
                self.assertEqual(quotas['providers'], {
                    name: None if name in omitted else value for name, value in outputs.items()
                })
                # Oversized answers come from present scripts and stay off the list.
                self.assertNotIn('missing_fetchers', quotas)
                self.request(child, request_id + 1)
                status = self.response(child)
                self.assertEqual(status['status'], {'ok': True})
                self.assertEqual(status['sequence'], reply['sequence'] + 1)

    def test_quota_frame_exact_limit_and_deterministic_tie_preserve_cache(self):
        providers = {'z': 'é\\', 'a': 'é\\', 'small': 'x'}
        response = {'version': 1, 'id': 42, 'quotas': {'providers': providers}}
        original = json.dumps(response, separators=(',', ':')) + '\n'
        with patch.object(channel, 'MAX_FRAME', len(original.encode('utf-8'))):
            self.assertEqual(channel._response_frame(response), original)
        # The JSON body alone fits, but including the newline takes it over.
        with patch.object(channel, 'MAX_FRAME', len(original.encode('utf-8')) - 1):
            fitted = channel._response_frame(response)
            self.assertTrue(fitted.endswith('\n'))
            self.assertLessEqual(len(fitted.encode('utf-8')), channel.MAX_FRAME)
            self.assertEqual(json.loads(fitted)['quotas']['providers'], {
                'z': 'é\\', 'a': None, 'small': 'x',
            })
        self.assertEqual(providers, {'z': 'é\\', 'a': 'é\\', 'small': 'x'})
        self.assertEqual(channel._response_frame(response), original)

    def test_eof_cleans_in_flight_quota_fetcher(self):
        with tempfile.TemporaryDirectory() as folder:
            tools_dir = Path(folder)
            pidfile = tools_dir / 'quota_pid'
            (tools_dir / 'fetch_agy_quota.py').write_text(
                f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); time.sleep(60)\n",
                encoding='utf-8',
            )
            setup = f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {str(tools_dir)!r}"
            child = self.start("    return {'ok': True}", setup)
            child.stdin.write((json.dumps({'version': 1, 'op': 'quotas', 'id': 1, 'show_qwen': False}) + '\n').encode())
            child.stdin.flush()
            self.assertIn('quotas', self.response(child, timeout=2))

            deadline = time.monotonic() + 4.0
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pidfile.exists(), 'quota fetcher did not start')
            fetcher_pid = int(pidfile.read_text(encoding='utf-8').strip())

            child.stdin.close()
            self.assertTrue(self.response(child, timeout=4)['closed'])
            child.wait(timeout=4)
            stat = Path(f'/proc/{fetcher_pid}/stat')
            self.assertTrue(not stat.exists() or stat.read_text().split()[2] == 'Z', f'live quota fetcher {fetcher_pid}')

    def test_quota_cleanup_with_exited_leader_and_stubborn_descendant(self):
        for scan_override in ('', 'return True', 'raise PermissionError()'):
            with self.subTest(scan_override=scan_override), tempfile.TemporaryDirectory() as folder:
                tools_dir = Path(folder)
                pidfile = tools_dir / 'descendant_pid'
                leader_file = tools_dir / 'leader_pid'
                unrelated = self.start("    return {}")
                descendant = f"""
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(pidfile)!r}).write_text(str(os.getpid()))
time.sleep(10)
"""
                (tools_dir / 'fetch_agy_quota.py').write_text(f"""
import os, subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, '-c', {descendant!r}])
while not Path({str(pidfile)!r}).exists():
    time.sleep(0.01)
Path({str(leader_file)!r}).write_text(str(os.getpid()))
print('{{"accounts":[]}}')
""")
                setup = f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {str(tools_dir)!r}"
                if scan_override:
                    setup += f"\ndef uncertain_scan(group_id):\n    {scan_override}\n"
                    setup += "channel._group_has_live_members = uncertain_scan"
                child = self.start("    return {}", setup)
                child.stdin.write(b'{"version":1,"id":1,"op":"quotas"}\n')
                child.stdin.flush()
                self.assertIn('quotas', self.response(child))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        leader_pid = int(leader_file.read_text())
                        if self.process_state(leader_pid) in {b'Z', b'X'}:
                            break
                    except (FileNotFoundError, ValueError):
                        pass
                    time.sleep(0.01)
                else:
                    self.fail('quota group leader did not exit')
                pid = int(pidfile.read_text())
                child.stdin.close()
                if not scan_override:
                    self.assertTrue(self.response(child, timeout=3)['closed'])
                    self.assertEqual(child.wait(timeout=3), 0)
                else:
                    self.assertNotEqual(child.wait(timeout=3), 0)
                    self.assertEqual(child.stdout.read(), b'')
                self.assertIn(self.process_state(pid), {b'Z', b'X'}, f'live quota descendant {pid}')
                self.request(unrelated)
                self.assertEqual(self.response(unrelated)['status'], {})

    @staticmethod
    def process_state(pid):
        try:
            return Path(f'/proc/{pid}/stat').read_bytes().rsplit(b")", 1)[1].split()[0]
        except FileNotFoundError:
            return b'X'

    def test_isolated_installation_without_fetchers_keeps_serving_status(self):
        with tempfile.TemporaryDirectory() as folder:
            helper_dir = Path(folder) / 'installed'
            helper_dir.mkdir()
            home = Path(folder) / 'home'
            home.mkdir()
            shutil.copyfile(DIRECTORY / 'status_channel.py', helper_dir / 'status_channel.py')
            setup = f"""
os.environ['HOME'] = {str(home)!r}
os.environ.pop('HERDR_NIGHT_WATCH_TOOLS', None)
from unittest.mock import patch
quota_worker = patch.object(channel.QuotaRefresher, '_loop').start()
"""
            child = self.start(
                "    return {'pid': os.getpid(), 'worker_started': quota_worker.called}",
                setup, helper_dir=helper_dir,
            )
            self.request(child)
            first = self.response(child)
            for request_id, show_qwen in ((2, False), (3, True)):
                child.stdin.write((json.dumps({
                    'version': 1, 'id': request_id, 'op': 'quotas', 'show_qwen': show_qwen,
                }) + '\n').encode())
                child.stdin.flush()
                self.assertEqual(self.response(child), {
                    'version': 1, 'id': request_id,
                    'error': 'ValueError: Unsupported status protocol request',
                })
            self.request(child, 4)
            last = self.response(child)
            self.assertEqual(last['id'], 4)
            self.assertEqual(last['sequence'], first['sequence'] + 1)
            self.assertEqual(last['status'], {'pid': first['status']['pid'], 'worker_started': False})

    def test_partial_override_with_failing_fetcher_keeps_serving_quotas(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'fetch_qwen_quota.py').write_text('raise SystemExit(1)\n')
            child = self.start(
                "    return {}",
                f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}",
            )
            request_id = 0
            for show_qwen in (False, True):
                deadline = time.monotonic() + 4
                while True:
                    request_id += 1
                    child.stdin.write((json.dumps({
                        'version': 1, 'id': request_id, 'op': 'quotas', 'show_qwen': show_qwen,
                    }) + '\n').encode())
                    child.stdin.flush()
                    quotas = self.response(child)['quotas']
                    if not quotas['pending'] and ('qwen' in quotas['providers']) == show_qwen:
                        break
                    self.assertLess(time.monotonic(), deadline, 'quota generation did not finish')
                    time.sleep(0.01)
                self.assertIsNone(quotas['providers']['qwen' if show_qwen else 'agy'])
                # A present but failing script is never reported as missing.
                self.assertEqual(quotas['missing_fetchers'], ['agy', 'codex', 'claude'])

    def quotas_settled(self, child, show_qwen, request_id, settled, timeout=4):
        deadline = time.monotonic() + timeout
        while True:
            request_id += 1
            child.stdin.write((json.dumps({
                'version': 1, 'id': request_id, 'op': 'quotas', 'show_qwen': show_qwen,
            }) + '\n').encode())
            child.stdin.flush()
            quotas = self.response(child)['quotas']
            if not quotas['pending'] and settled(quotas):
                return quotas, request_id
            self.assertLess(time.monotonic(), deadline, 'quota generation did not finish')
            time.sleep(0.01)

    def test_partial_installation_lists_only_absent_fetchers(self):
        with tempfile.TemporaryDirectory() as folder:
            agy = 'print(' + repr(json.dumps({'accounts': []})) + ')\n'
            qwen = 'print(' + repr(json.dumps({'month': {'remaining_percent': 80}})) + ')\n'
            (Path(folder) / 'fetch_agy_quota.py').write_text(agy, encoding='utf-8')
            # A present script that hangs keeps its provider off the list.
            (Path(folder) / 'fetch_claude_quota.py').write_text('import time; time.sleep(60)\n', encoding='utf-8')
            (Path(folder) / 'fetch_qwen_quota.py').write_text(qwen, encoding='utf-8')
            child = self.start(
                "    return {}",
                f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}\n"
                "channel.QUOTA_FETCHER_TIMEOUTS['claude'] = 0.5",
            )
            child.stdin.write((json.dumps({
                'version': 1, 'id': 1, 'op': 'quotas', 'show_qwen': False,
            }) + '\n').encode())
            child.stdin.flush()
            # A pending generation carries no list; it belongs to measured generations.
            self.assertNotIn('missing_fetchers', self.response(child, timeout=2)['quotas'])
            quotas, request_id = self.quotas_settled(child, False, 1, lambda quotas: True)
            self.assertEqual(quotas['providers'], {
                'agy': json.dumps({'accounts': []}) + '\n', 'codex': None, 'claude': None,
            })
            self.assertEqual(quotas['missing_fetchers'], ['codex'])

            # The same generation answers identical on every poll.
            again, request_id = self.quotas_settled(child, False, request_id, lambda quotas: True)
            self.assertEqual(again, quotas)

            # Qwen is served once it is shown; the list does not change.
            shown, _ = self.quotas_settled(
                child, True, request_id, lambda quotas: 'qwen' in quotas['providers'])
            self.assertEqual(shown['providers']['qwen'], json.dumps({'month': {'remaining_percent': 80}}) + '\n')
            self.assertEqual(shown['missing_fetchers'], ['codex'])
            self.request(child, request_id + 100)
            self.assertEqual(self.response(child)['status'], {})
            child.stdin.close()
            self.assertTrue(self.response(child)['closed'])
            child.wait(timeout=4)

    def test_hidden_qwen_is_missing_only_once_shown(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'fetch_agy_quota.py').write_text('raise SystemExit(1)\n', encoding='utf-8')
            child = self.start(
                "    return {}",
                f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}",
            )
            hidden, request_id = self.quotas_settled(child, False, 0, lambda quotas: True)
            self.assertEqual(hidden['missing_fetchers'], ['codex', 'claude'])
            self.assertNotIn('qwen', hidden['providers'])
            shown, _ = self.quotas_settled(
                child, True, request_id, lambda quotas: 'qwen' in quotas['providers'])
            self.assertIsNone(shown['providers']['qwen'])
            self.assertEqual(shown['missing_fetchers'], ['codex', 'claude', 'qwen'])

    def test_full_installation_omits_missing_fetchers(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ('fetch_agy_quota.py', 'fetch_codex_quota.py',
                         'fetch_claude_quota.py', 'fetch_qwen_quota.py'):
                script = Path(folder) / name
                script.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
                script.chmod(0o755)
            child = self.start(
                "    return {}",
                f"os.environ['HERDR_NIGHT_WATCH_TOOLS'] = {folder!r}",
            )
            quotas, _ = self.quotas_settled(child, True, 0, lambda quotas: True)
            self.assertEqual(quotas['providers'], {
                'agy': None, 'codex': None, 'claude': None, 'qwen': None,
            })
            self.assertNotIn('missing_fetchers', quotas)
        self.assertEqual(
            channel._missing_quota_fetchers(
                channel._quota_fetcher_specs(DIRECTORY.parent / 'tools', show_qwen=True)),
            [],
        )

    def test_frame_limit_keeps_missing_fetchers_field(self):
        providers = {'codex': 'x' * 600, 'claude': 'y' * 300}
        quotas = {'pending': False, 'quota_generation': 3, 'providers': providers,
                  'missing_fetchers': ['codex', 'claude']}
        response = {'version': 1, 'id': 7, 'quotas': quotas}
        full = channel._response_frame(response)
        with patch.object(channel, 'MAX_FRAME', len(full.encode('utf-8')) - 400):
            line = channel._response_frame(response)
        self.assertLessEqual(len(line.encode('utf-8')), channel.MAX_FRAME)
        fitted = json.loads(line)
        self.assertEqual(fitted['quotas']['missing_fetchers'], ['codex', 'claude'])
        self.assertEqual(fitted['quotas']['providers'], {'codex': None, 'claude': 'y' * 300})
        self.assertEqual(channel._response_frame(response), full)

    def test_installed_fetcher_next_to_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            helper_dir = Path(folder) / 'installed'
            helper_dir.mkdir()
            shutil.copyfile(DIRECTORY / 'status_channel.py', helper_dir / 'status_channel.py')
            fetcher = helper_dir / 'fetch_agy_quota.py'
            fetcher.touch()
            setup = f"""
os.environ['HOME'] = {folder!r}
os.environ.pop('HERDR_NIGHT_WATCH_TOOLS', None)
"""
            child = self.start(
                "    return {'fetcher': str(channel._resolve_fetcher_script("
                "channel._quota_tools_dir(), 'fetch_agy_quota.py'))}",
                setup, helper_dir=helper_dir,
            )
            self.request(child)
            self.assertEqual(self.response(child)['status']['fetcher'], str(fetcher))


class WatcherStatusCompatibilityTests(unittest.TestCase):
    def test_existing_cli_and_payload_match_across_states(self):
        import importlib.util
        import io
        from unittest.mock import patch
        from contextlib import redirect_stdout

        spec = importlib.util.spec_from_file_location(
            "status_fixture_watcher", DIRECTORY / "herdr-night-watch.py"
        )
        watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watcher)
        cases = [
            (None, None),
            ({"dry_run": True}, None),
            (
                {"run_id": "fixture"},
                {
                    "warning_id": "fixture-warning",
                    "cancelable_until": "2099-01-01T00:00:00+00:00",
                },
            ),
            ({"outcome": "cancelled"}, None),
        ]
        for state, warning in cases:
            with (
                self.subTest(state=state),
                patch.object(watcher, "reset_stale_run_after_restart"),
                patch.object(
                    watcher, "load_json", side_effect=[state, warning, state, warning]
                ),
                patch.object(
                    watcher,
                    "utc_now",
                    return_value=watcher.datetime(
                        2026, 1, 1, tzinfo=watcher.timezone.utc
                    ),
                ),
                patch.object(
                    watcher, "preferred_completion_action", return_value="sleep"
                ),
                patch.object(watcher, "preferred_warning_seconds", return_value=300),
                patch.object(
                    watcher, "live_agent_summary", return_value={"available": False}
                ),
            ):
                payload = watcher.status_payload()
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(watcher.status(), 0)
                self.assertEqual(payload, json.loads(output.getvalue()))

    def test_native_boot_marker_skips_powershell_only_in_status_budget(self):
        import importlib.util
        from unittest.mock import patch

        spec = importlib.util.spec_from_file_location(
            "boot_fixture_watcher", DIRECTORY / "herdr-night-watch.py"
        )
        watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watcher)
        watcher._STATUS_WINDOWS_BOOT_ID = "fixture-native-marker"
        watcher._STATUS_DEADLINE = time.monotonic() + 5
        with patch.object(
            watcher,
            "powershell_executable",
            side_effect=AssertionError("console probe"),
        ):
            self.assertEqual(watcher.windows_boot_id(), "fixture-native-marker")
        watcher._STATUS_DEADLINE = None
        with (
            patch.object(watcher, "powershell_executable", return_value=None) as probe,
            patch.object(watcher, "record_diagnostic"),
        ):
            self.assertIsNone(watcher.windows_boot_id())
            probe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
