"""Exercise report binding and serial dispatch without launching any verifier."""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    suite = runpy.run_path(str(SCRIPTS/'verify-direct-compatibility.py'))


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.local = self.root/'.local'
        self.verification = self.local/'verification'
        self.verification.mkdir(parents=True)
        self.enterContext(patch.dict(suite['main'].__globals__, ROOT=self.root))
        self.bundle = dict(name='test', commit='c', profile='release', payload=dict(sha256='payload'),
                           core_sha256='core', capture_sha256='capture')
        self.viewer = dict(mode='hd', interactive=True, hd=True, bandwidth_mode='automatic', connected=True,
                           handshake=dict(interactive=True, receipt=True, images=3))
        self.raw = dict(passed=True, sealed_after_run=True, browser='chromium', version='151',
                        installed_bundle=self.bundle, verifier_sha256='driver', browser_sha256='browser',
                        capture=dict(backend='headless', kind='headless-capture', sha256='capture'),
                        render_backend=dict(kind='headless'), connection=dict(viewer=self.viewer), running_core_sha256='core')

    def test_cases_preserve_browser_and_option_constraints(self):
        plan = {k: suite['command'](k, '/fixture')[2] for k in suite['CASES']}
        self.assertEqual(len(plan), 13)
        self.assertNotIn('firefox-cancel', plan)
        for key, options in plan.items():
            self.assertEqual('--firefox-executable' in options, key.startswith('firefox-'))
            self.assertNotIn('--system-firefox-executable', options)
            if key.endswith('ime'):
                self.assertEqual(options[:6], ('--profile', 'release', '--direct-desktop', '--cycles', '32', '--reconnect-preedit'))
            if key.endswith('recovery'):
                self.assertEqual(options[:2], ('--browser', key.split('-')[0]))
        self.assertEqual(plan['chromium-audio'], ('--direct-desktop',))
        self.assertEqual(plan['firefox-microphone'], ('--direct-desktop', '--dpr', '2', '--firefox-executable', '/fixture'))

    def test_same_bundle_and_real_hd_handshake_required(self):
        def check(raw):
            return suite['observation']('chromium-transfer', raw, self.bundle, 'driver', 'browser')

        self.assertEqual(check(self.raw)['mode'], 'hd')
        for path in ('passed', 'sealed_after_run', 'browser', 'installed_bundle.commit', 'installed_bundle.payload.sha256',
                     'verifier_sha256', 'browser_sha256', 'running_core_sha256', 'render_backend.kind', 'capture.sha256',
                     'capture.kind', 'connection.viewer.mode', 'connection.viewer.handshake.receipt'):
            with self.subTest(path=path), self.assertRaises((ValueError, AssertionError)):
                raw = deepcopy(self.raw)
                dst = raw
                *parents, field = path.split('.')
                for parent in parents:
                    dst = dst[parent]
                dst[field] = False
                check(raw)

    def test_ime_checks_every_reconnected_viewer_and_lease(self):
        raw = dict(self.raw, mode='hd', reconnect_preedit=True, browser_engine='firefox', browser='157',
                   browser_executable_sha256='browser', viewer=self.viewer, cycles=[])
        for index in range(32):
            dpr = 1 if index % 2 else 2
            step = dict(method='reload' if index % 4 in (1, 2) else 'disconnect', lease_generation=index+2,
                        viewer=dict(self.viewer, dpr=dpr))
            raw['cycles'].append(dict(cycle=index, dpr=dpr, passed=True, preedit_reconnect=step))

        def observe():
            return suite['observation']('firefox-ime', raw, self.bundle, 'driver', 'browser')

        self.assertEqual(observe()['viewer_records'], 33)
        last = raw['cycles'][-1]['preedit_reconnect']
        for obj, change in [(last, dict(lease_generation=32)), (last, dict(method='reload')),
                            (last['viewer'], dict(dpr=2)), (last['viewer'], dict(bandwidth_mode='manual'))]:
            with self.subTest(change=change), patch.dict(obj, change):
                with self.assertRaises((AssertionError, ValueError)):
                    observe()

    def recovery(self):
        notes = dict(pid=100, id=1, window_generation='1')
        checks = {}
        for phase, owner, lease in [('initial', 1, 1), ('original_page', 1, 2), ('gateway', 2, 3),
                                    ('stalled_lock', 2, 4), ('core', 1, 1)]:
            step = checks[phase] = dict(notes=notes.copy(), viewer=dict(self.viewer, dpr=2), encoding='tight',
                                        connected_ms=1, notes_frame_ms=5, notes_input_ms=6,
                                        lease=dict(owner_generation=owner, lease_generation=lease,
                                                   terminal_count=lease-1))
            if phase in ('initial', 'core'):
                step.update(core_sha256='core', backend=dict(kind='headless'), capture=self.raw['capture'].copy())
            if phase in ('gateway', 'core'):
                step.update(old_token_status=403, old_cookie_status=401)
            if phase in ('original_page', 'stalled_lock'):
                step.update(original_page=True)
            if phase in ('stalled_lock', 'core'):
                step.update(protected_frame_ms=2, locker_frame_ms=3, unlocked_ms=4)
        checks['core']['notes']['pid'] = 101
        checks['shell'] = dict(notes=notes.copy(), detected_ms=1, ready_ms=2, notes_frame_ms=3, notes_input_ms=4)
        checks['exporter_blocked'] = dict(status='source_blocked', blocked_ms=1, restart_refused_ms=2)
        return dict(self.raw, mode='hd', cases=[dict(passed=True, dpr=2, browser='chromium',
                    version='151', browser_sha256='browser', checks=checks)])

    def test_recovery_requires_all_faults_and_valid_observations_after_replacement(self):
        raw = self.recovery()
        checks = raw['cases'][0]['checks']

        def observe():
            return suite['observation']('chromium-recovery', raw, self.bundle, 'driver', 'browser')

        self.assertEqual(observe()['viewer_records'], 5)
        with patch.dict(raw['cases'][0], held_key_recovery=True), self.assertRaises(AssertionError):
            observe()
        with patch.dict(checks['original_page'], held_key_events=[]), self.assertRaises(AssertionError):
            observe()
        for name in list(checks):
            with self.subTest(missing=name), patch.dict(checks):
                del checks[name]
                with self.assertRaises(AssertionError):
                    observe()
        changes = [('core.capture', 'sha256', 'different'), ('core', 'core_sha256', 'other'),
                   ('core.backend', 'kind', 'x11'), ('core.viewer', 'dpr', 1),
                   ('core', 'old_token_status', 200), ('core', 'notes_frame_ms', float('nan')),
                   ('core', 'unlocked_ms', 1), ('gateway', 'old_cookie_status', 200),
                   ('gateway.lease', 'owner_generation', 1), ('gateway', 'encoding', 'raw'),
                   ('stalled_lock.lease', 'lease_generation', 3), ('stalled_lock', 'protected_frame_ms', 4),
                   ('original_page.lease', 'terminal_count', 0), ('original_page', 'original_page', False),
                   ('shell.notes', 'pid', 101), ('shell', 'notes_input_ms', 2),
                   ('exporter_blocked', 'status', 'running'), ('exporter_blocked', 'restart_refused_ms', True)]
        for path, key, value in changes:
            target = checks
            for field in path.split('.'):
                target = target[field]
            with self.subTest(path=path, key=key), patch.dict(target, {key: value}):
                with self.assertRaises(AssertionError):
                    observe()

    def test_recovery_and_blur_must_match_the_running_browser(self):
        recovery = self.recovery()
        blur = dict(self.raw, browser=dict(name='chromium', version='151', sha256='browser'),
                    final_connection=self.raw['connection'])
        for key, raw in [('chromium-recovery', recovery), ('chromium-cancel', blur)]:
            with self.subTest(key=key):
                row = suite['observation'](key, raw, self.bundle, 'driver', 'browser')
                self.assertEqual(row['browser_sha256'], 'browser')
                with self.assertRaises(AssertionError):
                    suite['observation'](key, raw, self.bundle, 'driver', 'replacement')

    def test_missing_old_duplicate_or_external_report_rejected(self):
        log = self.root/'x.log'
        child = self.verification/'direct-transfer-one'
        child.mkdir()
        linked = self.verification/'direct-transfer-two'
        linked.symlink_to(child)
        for lines, seen in [([], set()), ([child], {child}), ([child, linked], set()), ([linked], set()),
                            ([self.root/child.name], set())]:
            log.write_text('\n'.join(map(str, lines)))
            with self.assertRaises(ValueError):
                suite['result_path'](log, 'transfer', seen)
        audio = self.local/'remote-audio-fresh'
        log.write_text(str(audio))
        self.assertEqual(suite['result_path'](log, 'audio', set()), audio/'result.json')

    def test_failed_or_inconsistent_child_cannot_pass(self):
        run = self.verification/'direct-transfer-test'
        run.mkdir()
        (self.root/'case.log').write_text(str(run))
        for status, code in [(True, 0), (True, 1), (False, 0)]:
            body = dict(self.raw, passed=status, private_url='do-not-echo')
            (run/'result.json').write_text(json.dumps(body))
            row = dict(case='chromium-transfer', exit_code=code, verifier_sha256='driver', log='case.log')
            suite['inspect_case'](row, self.root, self.bundle, {'chromium': {'sha256': 'browser'}}, set())
            self.assertEqual(row['passed'], status and code == 0)
            self.assertNotIn('do-not-echo', json.dumps(row))
            self.assertEqual(row['result_sha256'], suite['digest'](run/'result.json'))

    def test_recheck_selects_failures_of_same_release_without_rewriting_prior(self):
        path = self.root/'result.json'
        data = dict(scope=suite['SCOPE'], bundle=self.bundle, cases=[
            dict(case='chromium-ime', passed=True), dict(case='firefox-audio', passed=False)])
        path.write_text(json.dumps(data))
        selected, parent = suite['selection'](None, self.root, self.bundle)
        self.assertEqual(selected, {'firefox-audio'})
        self.assertEqual(parent['sha256'], suite['digest'](path))
        with self.assertRaises(ValueError):
            suite['selection'](None, self.root, self.bundle | {'commit': 'other'})
        with self.assertRaises(ValueError):
            suite['selection'](['chromium-files'], self.root, self.bundle)

    def test_serial_cli_preserves_failed_case_and_checks_release(self):
        product = self.root/'product'
        binary = product/'target/release/luma-compositor'
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'not executed')
        binary.chmod(0o700)
        release = Mock(store=self.root)
        manifest = dict(self.bundle, remote={'headless_capture_sha256': 'capture'})
        release.use_bundle.return_value = nullcontext(('test', product, manifest, None))
        invoked = []

        def launch(report, bundle, cases):
            (key, _, _), = cases
            self.assertEqual(bundle, ('--installed-bundle', str(self.root), 'test'))
            invoked.append(key)
            (report/(key+'.log')).write_text('no report')
            return [dict(case=key, log=key+'.log', exit_code=1, verifier_sha256='driver')]

        report = self.root/'report'
        args = ['verify', '--installed-bundle', str(self.root), 'test', '--report', str(report),
                '--firefox-executable', str(binary)]
        with patch.dict(suite['main'].__globals__, CHROMIUM=binary, Releases=lambda _: release, run_bundle_cases=launch), \
                patch('releasectl.Releases') as seal, patch.object(sys, 'argv', args), redirect_stdout(StringIO()):
            seal.return_value.validate.return_value = product, manifest
            self.assertEqual(suite['main'](), 1)
            seal.return_value.validate.assert_called_once_with('test')
        data = json.loads((report/'result.json').read_bytes())
        self.assertEqual(invoked, list(suite['CASES']))
        self.assertEqual(data['failed'], invoked)
        self.assertTrue(data['sealed_after_run'] and data['complete_suite'])
        self.assertFalse(data['passed'])


if __name__ == '__main__':
    unittest.main()
