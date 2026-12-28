"""Replay HD logs without running a desktop, browser or privileged process."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    import endurance_hd as hd
    verifier = runpy.run_path(str(SCRIPTS/'verify-endurance.py'))
    audit_report = verifier['audit_report']


class ViewerHome(unittest.TestCase):
    def test_hd_only_private_home_closes_after_browser_and_refuses_reuse(self):
        driver = SimpleNamespace(expect=None, sync_playwright=nullcontext)
        with (tempfile.TemporaryDirectory() as root,
              patch.object(sys, 'path', [str(SCRIPTS), *sys.path]),
              patch.dict(sys.modules, {'playwright.sync_api': driver})):
            import browser_fixture
            base = Path(root)
            home = base/'browser-home'
            (base/'browser-profile').mkdir()
            (base/'browser-profile/DevToolsActivePort').write_text('1234')
            resources = verifier['RESOURCE']
            with patch.object(browser_fixture, 'BrowserFixture') as launch:
                with ExitStack() as stack:
                    browser = hd.start_viewer(stack, resources, base, '/test/chromium')
                    self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(launch.call_args.kwargs['chromium_executable'], '/test/chromium')
                    env = launch.call_args.kwargs['environment']
                    self.assertEqual(env['HOME'], str(home))
                    self.assertEqual(env['XDG_RUNTIME_DIR'], str(home))
                    for key in ('config', 'data', 'cache', 'state'):
                        self.assertEqual(env[f'XDG_{key.upper()}_HOME'], str(home/key))
                    for key in ('DBUS_SESSION_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS', 'DBUS_STARTER_BUS_TYPE',
                                'AT_SPI_BUS_ADDRESS', 'SESSION_MANAGER', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET'):
                        self.assertEqual(env[key], '')
                    browser.close.side_effect = lambda: self.assertTrue(home.is_dir())
                    with self.assertRaises(FileExistsError):
                        hd.start_viewer(stack, resources, base, '/test/chromium')
                    launch.assert_called_once()
                browser.close.assert_called_once()
                self.assertFalse(home.exists())
                browser.close.side_effect = None
                with ExitStack() as stack:
                    resources['start_browser'](stack, base, {}, '/test/chromium')
                    self.assertIsNone(launch.call_args.kwargs.get('environment'))


class DirectEndurance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.roles = hd.DESKTOP + hd.VIEWER
        roots = {role: [i, i+10] for i, role in enumerate(self.roles, 100)}
        scene = dict(notes=[roots['demo'][0], 1, '1'], size=[1280, 800])
        self.report = dict(status='finished', input='hd', requested_seconds=120, elapsed_seconds=120,
                           period_seconds=50, warmup_cycles=1, steady_cycles=2, workload_finished=True,
                           roots=roots, scene=scene, session_status='stopped', session_failure=None,
                           host_backend='headless', capture=dict(backend='headless', kind='headless-capture',
                                                                sha256='a'*64),
                           viewer=dict(mode='hd', version='151', sha256='b'*64),
                           installed_bundle=dict(sealed_after_run=True))
        self.rows = [self.row(i, t) for i, t in enumerate((60, 60, 120), 1)]

    def row(self, cycle, stamp):
        row = dict(cycle=cycle, input='hd', encoding='tight', elapsed_seconds=stamp,
                   phase='warmup' if cycle == 1 else 'steady', first_frame_ms=200, workload_ms=500,
                   scroll_offset=48, roots=deepcopy(self.report['roots']), scene=deepcopy(self.report['scene']),
                   viewer=dict(mode='hd', hd=True, connected=True, interactive=True, bandwidth_mode='automatic',
                               handshake=dict(interactive=True, receipt=True, images=3), width=1280, height=800))
        for name in hd.STATES:
            active = name == 'connected'
            amount = 1000 if active else 300
            row[name] = dict(
                seconds=26, connection=dict(connections=int(active), phase='active' if active else 'fenced',
                                            lease_generation=cycle, terminal_count=cycle-int(active)),
                remote=dict(sent_down=4096, sent_up=200, readback_bytes=100, exported_frames=2),
                components={role: dict(pss_initial_kib=amount, pss_final_kib=amount) for role in self.roles},
                desktop_totals=dict(pss_initial_kib=amount*len(hd.DESKTOP), pss_final_kib=amount*len(hd.DESKTOP)))
        return row

    def audit(self, rows=None):
        (self.base/'result.json').write_text(json.dumps(self.report))
        (self.base/'samples.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in
                                                      (self.rows if rows is None else rows)))
        return audit_report(self.base)

    def test_short_run_keeps_states_and_viewer_separate(self):
        self.rows[-1]['connected']['components']['viewer_browser']['pss_final_kib'] += 200000
        report = self.audit()
        self.assertEqual(report['status'], 'short_run')
        self.assertTrue(all(report['checks'].values()))
        active, idle = (report['phases'][state] for state in hd.STATES)
        self.assertEqual(active['memory']['initial_kib'], 7000)
        self.assertEqual(idle['memory']['initial_kib'], 2100)
        self.assertEqual(active['component_pss']['viewer_browser']['growth_kib'], 200000)
        self.assertIsNone(active['rising_desktop_pss'])
        self.assertEqual(active['anonymous_memory']['samples_with_total_pss'], 0)

    def test_remote_totals_and_active_intervals_exclude_warmup(self):
        idle = self.rows[1]['disconnected']['remote']
        idle.update(dict.fromkeys(idle, 0))
        phases = self.audit()['phases']
        for field, value in self.rows[2]['connected']['remote'].items():
            self.assertEqual(phases['connected']['remote_totals'][field], value*2)
            self.assertEqual(phases['disconnected']['remote_totals'][field], value)
            self.assertEqual(phases['disconnected']['intervals_with_activity'][field], 1)

    def test_anonymous_pss_split_is_diagnostic_and_checks_group_totals(self):
        for row in self.rows:
            phase = row['connected']
            for role, item in phase['components'].items():
                item['pss_anon_final_kib'] = 1000 if role in hd.VIEWER else 0
            phase['components']['shell']['pss_anon_final_kib'] = row['cycle']
            phase['desktop_totals']['pss_anon_final_kib'] = row['cycle']
        summary = self.audit()['phases']['connected']['anonymous_memory']
        self.assertEqual((summary['initial_kib'], summary['final_kib']), (2, 3))
        for invalid in (-1, True, None, 2, 1001):
            rows = deepcopy(self.rows)
            rows[-1]['connected']['components']['shell']['pss_anon_final_kib'] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.audit(rows)

    def add_anonymous(self):
        for row in self.rows:
            for name in hd.STATES:
                for item in [*row[name]['components'].values(), row[name]['desktop_totals']]:
                    item.update(pss_anon_initial_kib=0, pss_anon_final_kib=0)

    def test_anon_phase_growth_pairs_every_boundary_including_final_retirement(self):
        self.rows.append(self.row(4, 180))
        self.report.update(steady_cycles=3, elapsed_seconds=180)
        self.add_anonymous()
        # The warmup is excluded. The first steady disconnected endpoint is the baseline.
        for phase, start, end in ((self.rows[0]['disconnected'], 0, 71),
                                  (self.rows[1]['disconnected'], 0, 100),
                                  (self.rows[2]['connected'], 105, 120),
                                  (self.rows[2]['disconnected'], 116, 109),
                                  (self.rows[3]['connected'], 112, 123),
                                  (self.rows[3]['disconnected'], 111, 106)):
            for item in (phase['components']['shell'], phase['desktop_totals']):
                item.update(pss_anon_initial_kib=start, pss_anon_final_kib=end)
        last = self.rows[-1]['disconnected']
        last['components']['viewer_browser']['pss_anon_final_kib'] = 200
        last['components']['gateway']['pss_anon_final_kib'] = 4
        last['desktop_totals']['pss_anon_final_kib'] += 4
        growth = self.audit()['anon_phase_growth']
        self.assertEqual(growth['steady_pairs'], 2)
        shell = dict(first_disconnected_kib=100, last_disconnected_kib=106, endpoint_delta_kib=6,
                     reconnect_kib=8, connected_kib=26, retirement_kib=-16, disconnected_kib=-12)
        self.assertEqual(growth['components']['shell'], shell)
        self.assertEqual(growth['components']['viewer_browser']['endpoint_delta_kib'], 200)
        self.assertEqual(growth['desktop'], dict(shell, last_disconnected_kib=110,
                                                endpoint_delta_kib=10, disconnected_kib=-8))
        # A missing intermediate transition invalidates even a complete endpoint difference.
        middle = self.rows[2]['disconnected']
        del middle['components']['shell']['pss_anon_final_kib'], middle['desktop_totals']['pss_anon_final_kib']
        self.assertIsNone(self.audit()['anon_phase_growth']['desktop'])

    def test_anon_phase_growth_never_bridges_missing_endpoints(self):
        legacy = self.audit()['anon_phase_growth']
        self.assertIsNone(legacy['desktop'])
        self.assertTrue(all(value is None for value in legacy['components'].values()))
        self.add_anonymous()
        for name in hd.STATES:
            for key in ('pss_anon_initial_kib', 'pss_anon_final_kib'):
                rows = deepcopy(self.rows)
                phase = rows[-1][name]
                phase['components']['shell'][key] = phase['desktop_totals'][key] = None
                with self.subTest(name=name, key=key):
                    growth = self.audit(rows)['anon_phase_growth']
                    self.assertIsNone(growth['desktop'])
                    self.assertIsNone(growth['components']['shell'])
                    self.assertEqual(growth['components']['gateway']['endpoint_delta_kib'], 0)
        self.rows[-1]['connected']['components']['viewer_display']['pss_anon_initial_kib'] = None
        growth = self.audit()['anon_phase_growth']
        self.assertIsNone(growth['components']['viewer_display'])
        self.assertEqual(growth['desktop']['endpoint_delta_kib'], 0)

    def test_anon_phase_growth_requires_a_complete_pair(self):
        self.add_anonymous()
        self.report['steady_cycles'] = 1
        self.assertIsNone(self.audit(self.rows[:2])['anon_phase_growth'])
        self.report['steady_cycles'] = 3
        self.assertIsNone(self.audit()['anon_phase_growth'])
        self.report['status'] = 'running'
        with patch.dict(audit_report.__globals__, observe_driver=lambda _: dict(status='running')):
            (self.base/'result.json').write_text(json.dumps(self.report))
            with (self.base/'samples.jsonl').open('ab') as log:
                log.write(b'{')
            audit = audit_report(self.base)
            self.assertTrue(audit['trailing_partial_record'])
            self.assertIsNone(audit['anon_phase_growth'])

    def test_each_phase_must_be_within_budget(self):
        row = self.rows[-1]['disconnected']
        row['components']['shell']['pss_final_kib'] += 140000
        row['desktop_totals']['pss_final_kib'] += 140000
        self.assertFalse(self.audit()['checks']['growth_budget'])

    def test_evicted_samples_require_distinct_traces_and_consistent_counts(self):
        self.report['resource_driver_sha256'] = 'c'*64
        for row in self.rows:
            for index, name in enumerate(hd.STATES):
                row[name]['frame_trace'] = dict(generation=2*row['cycle']+index, start=1, end=155, overwritten=27)
        self.assertEqual(self.audit()['status'], 'short_run')
        for change in (dict(generation=6), dict(start=154), dict(overwritten=156), dict(start=-1)):
            rows = deepcopy(self.rows)
            rows[-1]['disconnected']['frame_trace'].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.audit(rows)

    def test_incomplete_pss_bad_handshake_or_replaced_controller_cannot_pass(self):
        for path, value in (
            (('connected', 'components', 'demo', 'pss_final_kib'), None),
            (('disconnected', 'components', 'viewer_browser', 'pss_initial_kib'), None),
            (('connected', 'desktop_totals', 'pss_initial_kib'), 999),
            (('viewer', 'handshake', 'images'), 0), (('viewer', 'hd'), False),
            (('roots', 'gateway'), [1, 3]), (('roots', 'session'), [4, 7]),
            (('scene', 'notes'), [1, 2, '2']), (('connected', 'connection', 'lease_generation'), 1),
            (('disconnected', 'connection', 'phase'), 'active'), (('connected', 'remote', 'sent_down'), 0),
            (('scroll_offset',), 0), (('cycle',), 7), (('elapsed_seconds',), 1)):
            rows = deepcopy(self.rows)
            target = rows[-1]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.audit(rows)

    def test_short_or_incomplete_record_cannot_claim_full_duration(self):
        self.report['requested_seconds'] = 72 * 3600
        self.assertEqual(self.audit()['status'], 'failed')
        self.report.update(elapsed_seconds=72*3600)
        self.rows[-1]['elapsed_seconds'] = 72*3600
        self.assertFalse(self.audit()['checks']['trend_complete'])

    def test_six_hour_medians_flag_a_continuous_rise_below_the_budget(self):
        duration = 72*3600
        self.report.update(requested_seconds=duration, elapsed_seconds=duration, steady_cycles=72,
                           period_seconds=3590)
        self.rows = [self.rows[0]] + [self.row(i+1, i*3600) for i in range(1, 73)]
        for row in self.rows:
            for name in hd.STATES:
                row[name]['seconds'] = 1796
        self.assertEqual(self.audit()['status'], 'duration_met')
        for i, row in enumerate(self.rows):
            row['connected']['components']['shell']['pss_anon_final_kib'] = i
        audit = self.audit()
        self.assertEqual(audit['status'], 'duration_met')
        self.assertEqual(audit['phases']['connected']['memory_trends']['rising_anon_roles'], ['shell'])
        self.assertIsNone(audit['phases']['connected']['memory_trends']['rising_total_anon'])
        for i, row in enumerate(self.rows):
            state = row['connected']
            for role, component in state['components'].items():
                component['pss_anon_final_kib'] = i if role == 'shell' else 0
            state['components']['viewer_browser']['pss_anon_final_kib'] = 1000 - i
            state['desktop_totals']['pss_anon_final_kib'] = i
        audit = self.audit()
        self.assertEqual(audit['status'], 'duration_met')
        trends = audit['phases']['connected']['memory_trends']
        self.assertIs(trends['rising_total_anon'], True)
        self.assertEqual(trends['windows'][0]['total_anon_median_kib'], 3)
        self.assertIsNone(audit['phases']['disconnected']['memory_trends']['rising_total_anon'])
        for i, row in enumerate(self.rows):
            interval = row['connected']
            interval['components']['shell']['pss_final_kib'] += i
            interval['desktop_totals']['pss_final_kib'] += i
        audit = self.audit()
        self.assertTrue(audit['checks']['growth_budget'])
        self.assertTrue(audit['phases']['connected']['rising_desktop_pss'])
        self.assertFalse(audit['checks']['trend_complete'])
        self.assertEqual(audit['status'], 'failed')

    def test_wrong_backend_or_unsealed_package_fails(self):
        self.report['host_backend'] = 'x11'
        self.assertFalse(self.audit()['checks']['headless'])
        self.report['host_backend'] = 'headless'
        self.report['installed_bundle']['sealed_after_run'] = False
        self.assertEqual(self.audit()['status'], 'failed')
