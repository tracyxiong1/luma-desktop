from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    REPORT = runpy.run_path(str(SCRIPTS/'report-software-matrix.py'))


class MatrixReport(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.local = self.root/'.local'
        self.sessions = self.local/'verification'
        self.sessions.mkdir(parents=True)
        self.bundle = dict(name='build', commit='a'*40, profile='release', payload=dict(sha256='b'*64),
                           terminal={}, ime={})
        self.inputs = {name: dict(path='/fixtures/'+name, sha256='e'*64)
                       for name in ('electron', 'firefox', 'firefox_system', 'gesture_host', 'chromium')}
        self.inputs['orca'] = dict(source='bundle', path='/bundle/orca', entry_sha256='b'*64)
        self.first = dict(inputs=self.inputs, scope='M1 software matrix', bundle=self.bundle, passed=True, sealed_after_run=True,
                          complete_matrix=True, interaction_regressions=True, xwayland_drag_regressions=True,
                          cases=self.cases('m1'))

    def cases(self, stage, fixture=None):
        plan = REPORT['expected_cases'](stage, self.bundle, inputs=self.inputs, fixture=fixture, store='/store')
        return [dict(case=name, log=name+'.log', verifier_sha256='c'*64, exit_code=0,
                     command=['python', '-B', '/scripts/'+verifier, *options, '--installed-bundle', '/store', 'build'])
                for name, (verifier, options) in plan.items()]

    def test_full_report_requires_actual_driver_coverage_even_when_flags_are_true(self):
        checked = REPORT['checked_cases']
        for stage, count in zip(REPORT['MILESTONES'], (34, 62, 43, 23, 19), strict=True):
            cases = self.cases(stage)
            report = dict(self.first, scope=stage.upper()+' software matrix', overview_regressions=True,
                          complete_software_matrix=True, cases=cases)
            self.assertEqual(len(checked(report, stage, self.bundle, full=True)), count)
            cases.pop()
            with self.assertRaisesRegex(ValueError, 'missing cases'):
                checked(report, stage, self.bundle, full=True)
            self.assertEqual(len(checked(report, stage, self.bundle, full=False)), count-1)

    def test_full_reports_must_actually_use_the_required_options(self):
        for stage, name, option in (
            ('m1', 'rfb-recovery', '100'),
            ('m1', 'native-browser-paste', '--require-sensitive-menu-preservation'),
            ('m2', 'rfb-overview-actions', '--remote-input'),
            ('m3', 'rfb-notification-center', '--remote-input'),
            ('m4', 'chromium-microphone', '--shared-link'),
            ('m5', 'rfb-grouped-work', '--overflow'),
        ):
            with self.subTest(case=name):
                cases = self.cases(stage)
                report = dict(self.first, scope=stage.upper()+' software matrix', overview_regressions=True,
                              complete_software_matrix=True, cases=cases)
                command = next(row['command'] for row in cases if row['case'] == name)
                if option == '100':
                    command[command.index(option)] = '1'
                else:
                    command.remove(option)
                with self.assertRaisesRegex(ValueError, 'options'):
                    REPORT['checked_cases'](report, stage, self.bundle, full=True)

    def test_flatpak_fixture_is_optional_and_uniform_within_a_stage(self):
        for stage in ('m2', 'm3'):
            cases = self.cases(stage, fixture='/standalone')
            report = dict(self.first, scope=stage.upper()+' software matrix', overview_regressions=True, cases=cases)
            REPORT['checked_cases'](report, stage, self.bundle, full=True)
            affected = [row['command'] for row in cases if '--flatpak-fixture' in row['command']]
            self.assertGreater(len(affected), 1)
            command = affected[-1]
            command[command.index('/standalone')] = '/different'
            with self.assertRaisesRegex(ValueError, 'options'):
                REPORT['checked_cases'](report, stage, self.bundle, full=True)

    def test_m4_alternate_browser_and_orca_inputs_must_match_the_recorded_paths(self):
        self.inputs['firefox_native'] = self.inputs.pop('firefox_system')
        self.inputs['orca'].update(source='external', path='/external/orca')
        report = dict(self.first, scope='M4 software matrix', complete_software_matrix=True, cases=self.cases('m4'))
        REPORT['checked_cases'](report, 'm4', self.bundle, full=True)
        self.inputs['firefox_native']['path'] = '/other/firefox'
        with self.assertRaisesRegex(ValueError, 'options'):
            REPORT['checked_cases'](report, 'm4', self.bundle, full=True)

    def test_archived_bundled_chromium_uses_the_installed_browser(self):
        self.bundle['chromium'] = {}
        self.inputs.pop('chromium')
        for stage in ('m1', 'm4'):
            cases = self.cases(stage)
            report = dict(self.first, scope=stage.upper()+' software matrix', complete_software_matrix=True, cases=cases)
            REPORT['checked_cases'](report, stage, self.bundle, full=True)
            command = next(c['command'] for c in cases if c['case'] == 'chromium-dual-output')
            command[command.index('/store/versions/build/.local/chromium/chrome')] = '/other/chrome'
            with self.assertRaisesRegex(ValueError, 'options'):
                REPORT['checked_cases'](report, stage, self.bundle, full=True)

    def test_full_report_requires_the_external_executable_fingerprint(self):
        for inputs in (None, {}, dict(self.inputs, chromium=dict(path='/browser', sha256=''))):
            with self.subTest(inputs=inputs), self.assertRaisesRegex(ValueError, 'input'):
                REPORT['checked_cases'](dict(self.first, inputs=inputs), 'm1', self.bundle, full=True)

    def test_replay_checks_verifiers_and_release_names_in_selected_cases(self):
        for index, replacement in ((1, '-O'), (2, '/scripts/unrelated.py'), (-3, '--profile'), (-1, 'another')):
            changed = deepcopy(self.first)
            changed['cases'][0]['command'][index] = replacement
            with self.assertRaisesRegex(ValueError, 'unexpected verifier or release'):
                REPORT['checked_cases'](changed, 'm1', self.bundle, full=False)

    def test_hosts_follow_sessions_and_bundle_identity(self):
        run = self.sessions/'mixed-output'
        for host in ('headless', 'x11'):
            path = run/host
            path.mkdir(parents=True)
            (path/'session.json').write_text(json.dumps(dict(host_backend=host)))
        log = self.root/'case.log'
        log.write_text(f'{run}\n{run}/result.json\n')
        self.assertEqual(REPORT['observed_hosts'](log, self.local, self.bundle), ['headless', 'x11'])
        launcher = {key: self.bundle[key] for key in ('name', 'commit', 'payload')}
        log.write_text(json.dumps(dict(bundle=launcher, host_backend='x11')))
        self.assertEqual(REPORT['observed_hosts'](log, self.local, self.bundle), ['x11'])
        self.assertFalse(REPORT['observed_hosts'](log, self.local, dict(self.bundle, commit='d'*40)))
        (self.sessions/'foreign').symlink_to(self.root)
        (self.root/'session.json').write_text(json.dumps(dict(host_backend='headless')))
        log.write_text(str(self.sessions/'foreign'))
        self.assertFalse(REPORT['observed_hosts'](log, self.local, self.bundle))

    def test_partial_mixed_unsealed_and_duplicate_cases_fail(self):
        for change in (dict(complete_matrix=False), dict(interaction_regressions=False),
                       dict(xwayland_drag_regressions=False), dict(sealed_after_run=False),
                       dict(bundle=dict(self.bundle, name='another')), dict(cases=self.first['cases']*2)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                REPORT['checked_cases'](dict(self.first, **change), 'm1', self.bundle, full=True)

    def write_matrix(self, failed_stage):
        for stage in REPORT['MILESTONES']:
            report = deepcopy(self.first)
            report.update(scope=stage.upper()+' software matrix', overview_regressions=True,
                          complete_software_matrix=True, cases=self.cases(stage))
            if stage == failed_stage:
                report['cases'][0]['exit_code'] = 1
                report['passed'] = False
            (self.root/stage).mkdir()
            (self.root/stage/'result.json').write_text(json.dumps(report))
            for case in report['cases']:
                (self.root/stage/case['log']).write_text('')

    def test_selected_pass_is_reported_separately(self):
        self.write_matrix('m1')
        again = self.root/'m1-recheck'
        again.mkdir()
        first = self.first['cases'][0]
        (again/'result.json').write_text(json.dumps(dict(self.first, cases=[first], complete_matrix=False)))
        report = REPORT['summarize']
        with patch.dict(report.__globals__, replay_clicks=lambda *_: dict(devbox_budget_met=True)):
            result = report(self.root, self.local, [again])
        self.assertFalse(result['passed'])
        self.assertEqual(result['functional_failures'], 1)
        self.assertEqual(result['stages']['m1']['failed'], [first['case']])
        self.assertEqual(result['stages']['m1']['without_passing_recheck'], [])

        # Moving the harness or the sealed installation is fine. A different
        # input route or verifier cannot establish that the original case passed.
        moved = deepcopy(first)
        moved['command'][2] = '/moved/' + Path(first['command'][2]).name
        moved['command'][-2] = '/another/store'
        alternate = deepcopy(moved)
        alternate['command'].insert(3, '--remote-input')
        revised = dict(moved, verifier_sha256='e' * 64)
        for case, changes in ((moved, []), (alternate, ['options']), (revised, ['verifier'])):
            with self.subTest(changes=changes), patch.dict(
                    report.__globals__, replay_clicks=lambda *_: dict(devbox_budget_met=True)):
                (again/'result.json').write_text(json.dumps(dict(self.first, cases=[case], complete_matrix=False)))
                result = report(self.root, self.local, [again])
                stage = result['stages']['m1']
                self.assertEqual(stage['without_passing_recheck'], [first['case']] if changes else [])
                self.assertEqual(stage['rechecks'][first['case']][0].get('changes', []), changes)
                self.assertFalse(result['passed'])

    def test_full_m4_repeat_has_its_own_gate_and_preserves_first_failure(self):
        self.write_matrix('m4')
        original = self.root/'m4'/'result.json'
        first = json.loads(original.read_bytes())
        case = 'chromium-latency-loss-0'
        measurement = dict(case=case, verifier_sha256='a'*64, command=[
            'python', '-B', 'measure-latency.py', '--samples', '100', '--report-dir', '/first/'+case,
            '--installed-bundle', '/store', self.bundle['name']])
        first.update(matrix_sha256='d'*64, latency=[measurement])
        original.write_text(json.dumps(first))
        again = self.root/'repeat'
        again.mkdir()
        second = deepcopy(first)
        second['passed'] = True
        second['cases'][0]['exit_code'] = 0
        second['latency'][0]['command'][-4] = '/again/'+case
        report = REPORT['summarize']

        def run(record, budget=True):
            (again/'result.json').write_text(json.dumps(record))
            with patch.dict(report.__globals__, replay_clicks=lambda path, _: dict(
                    devbox_budget_met=budget if path == again else True)):
                return report(self.root, self.local, [again])

        result = run(second)
        self.assertFalse(result['passed'])
        self.assertFalse(result['first_m4_gate_met'])
        self.assertTrue(result['clicks']['devbox_budget_met'])
        self.assertEqual(result['functional_failures'], 1)
        with self.assertRaisesRegex(ValueError, 'Repeated report'):
            report(self.root, self.local, [original.parent])
        with self.assertRaisesRegex(ValueError, 'Repeated report'), patch.dict(
                report.__globals__, replay_clicks=lambda *_: dict(devbox_budget_met=True)):
            report(self.root, self.local, [again, again])
        self.assertTrue(result['stages']['m4']['full_repeats'][0]['gate_met'])
        self.assertFalse(run(second, False)['stages']['m4']['full_repeats'][0]['gate_met'])
        for bad in (dict(second, passed=False), dict(second, cases=first['cases'])):
            self.assertFalse(run(bad)['stages']['m4']['full_repeats'][0]['gate_met'])

        one = dict(second, cases=second['cases'][:1], complete_software_matrix=False, latency=[])
        selected = run(one)
        self.assertNotIn('full_repeats', selected['stages']['m4'])
        self.assertFalse(selected['passed'])
        for change in ('inputs', 'matrix', 'incomplete', 'verifier', 'options', 'latency', 'samples', 'command'):
            bad = deepcopy(second)
            if change == 'inputs':
                bad['inputs']['firefox']['sha256'] = 'f'*64
            elif change == 'matrix':
                bad['matrix_sha256'] = 'b'*64
            elif change == 'incomplete':
                bad['cases'].pop()
            elif change == 'verifier':
                bad['cases'][0]['verifier_sha256'] = 'b'*64
            elif change == 'options':
                bad['cases'][0]['command'].insert(3, '--remote-input')
            elif change == 'latency':
                bad['latency'][0]['verifier_sha256'] = 'b'*64
            elif change == 'samples':
                bad['latency'][0]['command'][4] = '1'
            else:
                bad['latency'][0]['command'][-5] = '--other'
            with self.subTest(change=change), self.assertRaises(ValueError):
                run(bad)

    def test_missing_or_malformed_verifier_digest_is_not_comparable(self):
        for digest in (None, '', 'a' * 63, 'g' * 64, 1):
            case = dict(self.first['cases'][0], verifier_sha256=digest)
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, 'verifier digest'):
                REPORT['checked_cases'](dict(self.first, cases=[case]), 'm1', self.bundle, full=False)

    def test_click_replay_checks_raw_report_and_coverage(self):
        records = []
        for browser in ('chromium', 'firefox'):
            for loss in (0, 1):
                case = f'{browser}-latency-loss-{loss}'
                (self.root/case).mkdir()
                (self.root/case/'result.json').write_bytes(b'{}')
                records.append(dict(case=case, valid=True, browser=browser, tcp_loss_percent=loss, exit_code=0,
                                    latency_mode='hd', devbox_budget_met=True,
                                    report_sha256=hashlib.sha256(b'{}').hexdigest(),
                                    observations=[dict(link='rtt20-50mbps', p95_ms=120.0)]))
        report = dict(bundle=self.bundle, devbox_budget_ms=120, devbox_budget_met=True,
                      latency_mode='hd', latency=records)
        replay = REPORT['replay_clicks']
        with patch.dict(REPORT['M4'], latency_result=lambda *_: (True, records[0]['observations'])):
            self.assertTrue(replay(self.root, report)['devbox_budget_met'])
            # A displayed 120.0 is insufficient if the unrounded upper bound is above budget.
            for record in records:
                record['observations'][0]['p95_ms'] = 120.014517
            with self.assertRaisesRegex(ValueError, 'budget mismatch'):
                replay(self.root, report)
            for record in records:
                record['devbox_budget_met'] = False
            self.assertFalse(replay(self.root, dict(report, devbox_budget_met=False))['devbox_budget_met'])
            for record in records:
                record['observations'][0]['p95_ms'] = 120.0
                record['devbox_budget_met'] = True
            with self.assertRaises(ValueError):
                replay(self.root, dict(report, latency=records[:2]*2))
            with self.assertRaises(ValueError):
                replay(self.root, dict(report, devbox_budget_met=False))
            (self.root/records[0]['case']/'result.json').write_bytes(b'{"edited":true}')
            with self.assertRaises(ValueError):
                replay(self.root, report)
