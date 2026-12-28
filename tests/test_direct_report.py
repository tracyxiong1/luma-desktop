"""Offline checks for same-release HD replay. No desktop or browser is launched."""
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    replay = runpy.run_path(str(SCRIPTS/'report-direct-compatibility.py'))


class DirectReportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.capture = dict(kind='headless-capture', backend='headless', sha256='capture')
        self.bundle = dict(name='new', profile='release', commit='rev', payload=dict(sha256='payload'),
                           capture_sha256='capture', core_sha256='core')

    def test_daily_replay_binds_the_original_log_and_child(self):
        scripts = self.root/'scripts'
        scripts.mkdir()
        driver = scripts/'verify-direct-compatibility.py'
        child = scripts/'verify-direct-transfer.py'
        driver.write_text('suite')
        child.write_text('transfer')
        digest = replay['DIGEST']
        data = self.root/'.local/verification/direct-transfer-one'
        data.mkdir(parents=True)
        path = data/'result.json'
        viewer = dict(mode='hd', interactive=True, hd=True, bandwidth_mode='automatic', connected=True,
                      handshake=dict(interactive=True, receipt=True, images=3))
        raw = dict(passed=True, sealed_after_run=True, installed_bundle=self.bundle, running_core_sha256='core',
                   render_backend=dict(kind='headless'), capture=self.capture, verifier_sha256=digest(child),
                   browser='chromium', version='151', browser_sha256='browser', connection=dict(viewer=viewer))
        path.write_text(json.dumps(raw))
        key = 'chromium-transfer'
        log = self.root/(key + '.log')
        log.write_text(str(data) + '\n')
        suite = replay['SUITE']
        row = dict(case=key, log=log.name, log_sha256=digest(log), result=str(path), result_sha256=digest(path),
                   verifier_sha256=digest(child), command=['python', '-B', str(child), '--installed-bundle', 'store', 'new'],
                   passed=True, child_passed=True, exit_code=0,
                   observed=suite['observation'](key, raw, self.bundle, digest(child), 'browser'))
        summary = dict(passed=True, scope=suite['SCOPE'], complete_suite=True, sealed_after_run=True,
                       inputs_unchanged=True, failed=[], omitted=[], recheck_of=None, jobs=1, selected=[key],
                       inputs=dict(chromium=dict(path=str(suite['CHROMIUM']), source='system', sha256='browser')),
                       exclusions=[], driver_sha256=digest(driver),
                       cases=[row], bundle=self.bundle)

        def run():
            (self.root/'result.json').write_text(json.dumps(summary))
            with patch.dict(suite, CASES={key: suite['CASES'][key]}):
                return replay['check_daily'](self.root, self.root/'.local', set())

        self.assertEqual(run()['cases'][0]['run'], data.name)
        for target, change in [(summary, dict(cases=[row, row])), (summary, dict(recheck_of={'report': 'old'})),
                               (summary, dict(sealed_after_run=False)), (row, dict(log_sha256='bad')),
                               (summary['inputs']['chromium'], dict(path='/wrong-browser')),
                               (row, dict(observed={})), (row, dict(result=str(log))), (row, dict(exit_code=1))]:
            with self.subTest(change=list(change)), patch.dict(target, change), self.assertRaises(AssertionError):
                run()
        path.write_text(json.dumps(dict(raw, version='other')))
        with self.assertRaises(AssertionError):
            run()

    def test_shared_driver_cannot_be_omitted_or_replaced(self):
        file = self.root/'validation_browser.py'
        verify = replay['check_helper']
        self.assertFalse(verify({}, file))
        file.write_text('driver')
        raw = dict(source_sha256={file.name: replay['DIGEST'](file)})
        self.assertTrue(verify(raw, file))
        with self.assertRaises(KeyError):
            verify({}, file)
        file.write_text('changed')
        with self.assertRaises(AssertionError):
            verify(raw, file)
        file.unlink()
        with self.assertRaises(FileNotFoundError):
            verify(raw, file)

    def test_rollback_requires_the_old_pair_and_edited_document(self):
        old = dict(commit='bc8400fdf3e3f2d24f989c766018c9d00955f9b3', remote=dict(exporter_sha256='old-x'))
        new = dict(self.bundle, remote=dict(exporter_sha256='new-x', headless_capture_sha256='capture'))
        initial = dict(reduce_motion=False, dock_indicators=False, scheme='light')
        edited = dict(initial, reduce_motion=True)
        raw = dict(bundles=dict(new=new, old=old), sessions=[], roundtrips={
            'readonly': dict(merged=[], document_preserved=True, appearance=initial),
            'edited': dict(merged=['reduce_motion'], document_preserved=True, appearance=edited)})
        for phase in ('compatibility', 'first', 'readonly', 'return-readonly', 'edited', 'return-edited'):
            rollback = phase in ('readonly', 'edited')
            current, previous = ('old', 'new') if rollback else ('new', 'old')
            direct = not rollback and phase != 'compatibility'
            raw['sessions'].append(dict(phase=phase, active=current, previous=previous, profile_released=True,
                mode='--direct-desktop' if direct else '--with-remote', backend='headless' if direct else 'x11',
                dpr=2 if direct else 1, hd=True if direct else None, exporter_sha256='capture' if direct else current+'-x',
                saved=edited if phase == 'return-edited' else initial))
        run = replay['rollback']
        self.assertEqual(run(raw, self.bundle)['sessions'], 6)
        for target, change in [(raw['sessions'][0], dict(active='old')), (raw['sessions'][1], dict(exporter_sha256='new-x')),
                               (raw['roundtrips']['readonly'], dict(merged=['reduce_motion'])),
                               (raw['roundtrips']['edited'], dict(document_preserved=False)),
                               (raw['sessions'][-1], dict(saved=initial)), (new, dict(commit='other'))]:
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(AssertionError):
                run(raw, self.bundle)

        profiles = replay['profiles']
        initial['scheme'] = edited['scheme'] = 'dark'
        legacy = dict(raw['sessions'][2], phase='legacy', previous=None,
                      saved=dict(version=1, scheme='dark', reduce_motion=False))
        raw['sessions'].insert(0, legacy)
        raw.update(profile_roundtrip=True, legacy_settings_preserved=True)
        files = {name: 'ab'*32 for name in (*profiles.RECORDS, *profiles.TEXT, 'shortcuts.json')}
        raw['profile_checks'] = {s['phase']: dict(
            files=files.copy(), display_profile='disabled', scale=s['dpr'], ime_connected=True, ime_group='T14',
            ime_sha256='cd'*32, layout=['us', 'intl'], bindings=profiles.BINDINGS,
            desktop_item='Trip.txt', pins=profiles.PINS, calendar=True, restored_settings=True)
            for s in raw['sessions'] if s['phase'] != 'compatibility'}
        self.assertEqual(run(raw, self.bundle)['sessions'], 7)
        checks = raw['profile_checks']
        for target, change in [(legacy, dict(active='new')), (raw, dict(legacy_settings_preserved=False)),
                               (checks['edited'], dict(ime_connected=False)), (checks['legacy'], dict(bindings={})),
                               (checks['return-edited']['files'], {'display-virtual.json': 'ee'*32}),
                               (checks['first'], dict(pins=[])), (checks['readonly'], dict(display_profile='loaded')),
                               (raw['roundtrips']['readonly'], dict(merged=['reduce_motion']))]:
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(AssertionError):
                run(raw, self.bundle)

    def test_exporter_recovery_requires_a_fresh_frame_after_each_handoff(self):
        steps = {}
        for name in ('initial', 'active_replacement', 'original_page', 'gateway', 'locked_replacement'):
            steps[name] = dict(encoding='tight', viewer=dict(dpr=2), notes=dict(pid=1),
                               connected_ms=1, notes_frame_ms=5, notes_input_ms=6,
                               old_token_status=403, old_cookie_status=401)
        for n, phase in enumerate(('active_replacement', 'locked_replacement'), 1):
            steps[phase].update(capture=self.capture, replacements=n, late_write_bytes=1,
                                frame_generation=1, stale_source_rejected=True)
        steps['original_page'].update(frame_generation=2, original_page=True)
        steps['gateway'].update(frame_generation=3)
        steps['locked_replacement'].update(protected_frame_ms=2, locker_frame_ms=3, unlocked_ms=4)
        steps['restart_limit'] = dict(error='restart_limit', replacements=2, blocked_ms=1, restart_refused_ms=2)
        case = dict(browser='chromium', dpr=2, checks=steps)
        verify = replay['exporter']
        self.assertEqual(len(verify(case, self.capture)), 5)
        for phase, change in [('gateway', dict(frame_generation=2)), ('original_page', dict(original_page=False)),
                              ('locked_replacement', dict(stale_source_rejected=False)),
                              ('active_replacement', dict(capture={})), ('restart_limit', dict(replacements=3))]:
            with self.subTest(phase=phase), patch.dict(steps[phase], change), self.assertRaises(AssertionError):
                verify(case, self.capture)
